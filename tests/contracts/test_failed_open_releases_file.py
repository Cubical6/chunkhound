"""Pin DuckDB file ownership when a provider open fails or outlives its caller."""

import asyncio
import gc
import subprocess
import sys
import threading
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import duckdb
import pytest

from chunkhound.core.config.config import Config
from chunkhound.core.exceptions import RustPipelineError
from chunkhound.daemon.server import ChunkHoundDaemon
from chunkhound.providers.database import serial_executor
from chunkhound.providers.database.duckdb_provider import DuckDBProvider
from chunkhound.providers.database.serial_executor import (
    DatabaseCompactionInProgressError,
    DatabaseOperationTimeoutError,
    DatabaseRustPipelineInProgressError,
    DatabaseTemporarilyUnavailableError,
)
from chunkhound.services.rust_pipeline_runner import (
    RustPhaseResult,
    run_rust_indexing_phase,
)
from chunkhound.utils import work_lock
from chunkhound.utils.duckdb_paths import duckdb_compaction_paths

_TIMEOUT = 30
_SELECT_FILES = "SELECT path FROM files"
_INSERT_KEPT_FILE = "INSERT INTO files (path, name) VALUES ('keep.py', 'keep')"
_SCHEMA_ERROR = "schema creation failed"
_MANAGER_ERROR = "manager extension load failed"


def _file_is_free(path: Path) -> bool:
    """Probe an existing database with an independent DuckDB process."""
    assert path.is_file(), f"Database missing at {path}"
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import duckdb,sys;duckdb.connect(sys.argv[1]).close()",
            str(path),
        ],
        timeout=_TIMEOUT,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        assert any(
            reason in result.stderr.lower()
            for reason in (
                "could not set lock",
                "being used by another process",
                "file is already open in",
            )
        ), result.stderr
    return result.returncode == 0


class _Gate:
    """Pause real database work until the test releases it."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

    def pause(self) -> None:
        """Announce entry and wait for permission to continue."""
        self.entered.set()
        assert self.release.wait(_TIMEOUT), "Database worker was not released"

    async def wait(self) -> None:
        """Wait for the worker checkpoint without blocking the event loop."""
        assert await asyncio.to_thread(self.entered.wait, _TIMEOUT), (
            "Database worker did not enter"
        )


@pytest.fixture
async def db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[DuckDBProvider]:
    monkeypatch.setattr(serial_executor, "COMPACT_SAMPLE_INTERVAL", 0)
    provider = DuckDBProvider(tmp_path / "chunks.db", base_directory=tmp_path)
    try:
        yield provider
    finally:
        await asyncio.wait_for(asyncio.to_thread(provider.close), _TIMEOUT)


@pytest.fixture
def configured_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(work_lock, "_lock", None)
    monkeypatch.setattr(work_lock, "_holders", 0)
    monkeypatch.setattr(work_lock, "_closed", False)
    work_lock.configure(tmp_path / "work.lock")


def _daemon_with_provider(root: Path, db: DuckDBProvider) -> ChunkHoundDaemon:
    """Register the provider for cleanup without starting daemon transports."""
    config = Config(
        target_dir=root,
        database={"path": root / "chunks.db"},
        embeddings_disabled=True,
    )
    daemon = ChunkHoundDaemon(
        config, args=None, socket_path="tcp:127.0.0.1:49153", project_dir=root
    )
    daemon.services = SimpleNamespace(provider=db)
    return daemon


async def _drain_executor(db: DuckDBProvider) -> None:
    """Wait for all previously submitted work without triggering an open."""
    barrier = db._executor._db_executor.submit(lambda: None)
    await asyncio.wait_for(asyncio.wrap_future(barrier), _TIMEOUT)


def _pause_connect_until_timeout(
    db: DuckDBProvider, monkeypatch: pytest.MonkeyPatch, gate: _Gate
) -> threading.Event:
    """Allow the caller's wait to expire while schema work is still blocked."""
    expire = threading.Event()
    create_schema = db._executor_create_schema
    resolve_timeout = db._executor.resolve_timeout

    def blocked_schema(conn: Any, state: dict[str, Any]) -> None:
        """Pause the open without replacing its real schema work."""
        gate.pause()
        create_schema(conn, state)

    def connect_timeout(operation_name: str) -> float:
        """Let the caller expire only while its executor work is still blocked."""
        if operation_name != "connect":
            return resolve_timeout(operation_name)
        assert gate.entered.wait(_TIMEOUT), "Connect did not reach schema creation"
        assert expire.wait(_TIMEOUT), "Test did not allow the caller to time out"
        return 0.0

    monkeypatch.setattr(db, "_executor_create_schema", blocked_schema)
    monkeypatch.setattr(db._executor, "resolve_timeout", connect_timeout)
    return expire


class _ConnectionProxy:
    """Forward operations to a real connection except at the injected boundary."""

    def __init__(self, conn: duckdb.DuckDBPyConnection) -> None:
        self._conn = conn

    def __getattr__(self, name: str) -> Any:
        """Forward operations without holding any additional connection."""
        return getattr(self._conn, name)


def _pause_compaction_copy(
    db: DuckDBProvider, monkeypatch: pytest.MonkeyPatch, gate: _Gate
) -> Path:
    """Pause the real copy while DuckDB holds its source and destination files."""
    paths = duckdb_compaction_paths(Path(db.db_path))
    connect = duckdb.connect

    class CopyConnection(_ConnectionProxy):
        """Pause the copy after the source has been attached."""

        def execute(self, query: str, *args: Any) -> duckdb.DuckDBPyConnection:
            """Hold the copy open with the source attached."""
            result = self._conn.execute(query, *args)
            if query.startswith("ATTACH "):
                gate.pause()
            return result

    def open_copy(database: str = ":memory:", *args: Any, **kwargs: Any) -> Any:
        """Intercept only the staged database's first open, during copying."""
        conn = connect(database, *args, **kwargs)
        if Path(database) == paths.compact_new and not gate.entered.is_set():
            return CopyConnection(conn)
        return conn

    monkeypatch.setattr(duckdb, "connect", open_copy)
    return paths.compact_backup


async def _scan(db: DuckDBProvider, root: Path) -> RustPhaseResult:
    """Run the production handoff around the injected native pipeline."""
    return await run_rust_indexing_phase(
        db=db,
        project_root=root,
        files_to_process=[],
        cleanup_scope=None,
        force_reindex=False,
        do_cleanup=True,
        config=None,
        embedding_provider=None,
        progress=None,
        diff_task=None,
        parse_task=None,
    )


def _pause_native_run(
    db: DuckDBProvider, monkeypatch: pytest.MonkeyPatch, gate: _Gate
) -> None:
    """Stand in for native work with its own real DuckDB connection."""
    import chunkhound_native as native

    def native_run(**kwargs: Any) -> None:
        """Hold an open database until the test lets the native run fail."""
        with duckdb.connect(str(db.db_path)) as conn:
            gate.pause()
            assert conn.execute(_SELECT_FILES).fetchall() == [("keep.py",)]
        raise RuntimeError("native run failed")

    monkeypatch.setattr(
        native, "IndexingPipeline", lambda config: SimpleNamespace(run=native_run)
    )


def _capture_compaction_connection(
    db: DuckDBProvider, monkeypatch: pytest.MonkeyPatch
) -> list[duckdb.DuckDBPyConnection]:
    """Capture the exact handle installed by a successful compaction swap."""
    installed: list[duckdb.DuckDBPyConnection] = []
    finalize = db._compact_finalize

    def capture(*args: Any, **kwargs: Any) -> int:
        """Keep the newly installed handle before any later executor work runs."""
        size = finalize(*args, **kwargs)
        installed.append(serial_executor._executor_local.connection)
        return size

    monkeypatch.setattr(db, "_compact_finalize", capture)
    return installed


async def _assert_compaction_connection_answers(
    db: DuckDBProvider, installed: duckdb.DuckDBPyConnection
) -> None:
    """Query the installed handle on its own thread without permitting auto-open."""

    def read_rows() -> list[tuple[Any, ...]]:
        """Read the preserved row from the exact handle the swap installed."""
        assert serial_executor._executor_local.connection is installed
        return installed.execute(_SELECT_FILES).fetchall()

    result = db._executor._db_executor.submit(read_rows)
    rows = await asyncio.wait_for(asyncio.wrap_future(result), _TIMEOUT)
    assert rows == [("keep.py",)]


async def test_shutdown_refusal_releases_file_before_daemon_cleanup(
    tmp_path: Path,
    db: DuckDBProvider,
    configured_lock: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    daemon = _daemon_with_provider(tmp_path, db)
    gate = _Gate()
    load = db._connection_manager._load_extensions

    def late_load() -> None:
        """Pause between guarded recovery and executor schema admission."""
        gate.pause()
        load()

    monkeypatch.setattr(db._connection_manager, "_load_extensions", late_load)
    connect = asyncio.create_task(asyncio.to_thread(db.connect))
    try:
        await gate.wait()
        await asyncio.wait_for(daemon._drain_database_work(), _TIMEOUT)
    finally:
        gate.release.set()
        with pytest.raises(DatabaseTemporarilyUnavailableError) as caught:
            await asyncio.wait_for(connect, _TIMEOUT)

    assert "shutting down" in str(caught.value)
    path = Path(db.db_path)
    free_before_cleanup = _file_is_free(path)
    await asyncio.wait_for(daemon.cleanup(), _TIMEOUT)
    free_after_cleanup = _file_is_free(path)

    assert free_before_cleanup, "The refused open kept the file locked before cleanup"
    assert free_after_cleanup, "Daemon cleanup left the file locked"


async def test_late_open_after_timeout_releases_file_and_allows_retry(
    db: DuckDBProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = _Gate()
    with monkeypatch.context() as patch:
        expire = _pause_connect_until_timeout(db, patch, gate)
        expire.set()
        try:
            with pytest.raises(DatabaseOperationTimeoutError) as caught:
                await asyncio.wait_for(asyncio.to_thread(db.connect), _TIMEOUT)
            assert caught.value.may_still_complete
        finally:
            gate.release.set()
            await _drain_executor(db)

    assert _file_is_free(Path(db.db_path))
    assert db.execute_query(_SELECT_FILES) == []


@pytest.mark.parametrize(
    ("owner", "refusal"),
    [
        ("compaction", DatabaseCompactionInProgressError),
        ("rust", DatabaseRustPipelineInProgressError),
    ],
)
async def test_refused_open_and_daemon_cleanup_leave_database_owner_intact(
    tmp_path: Path,
    db: DuckDBProvider,
    configured_lock: None,
    monkeypatch: pytest.MonkeyPatch,
    owner: str,
    refusal: type[DatabaseTemporarilyUnavailableError],
) -> None:
    daemon = _daemon_with_provider(tmp_path, db)
    db.connect()
    db.execute_query(_INSERT_KEPT_FILE)
    gate = _Gate()
    installed: list[duckdb.DuckDBPyConnection] = []
    job: asyncio.Task[int] | asyncio.Task[RustPhaseResult]
    if owner == "compaction":
        owned_path = _pause_compaction_copy(db, monkeypatch, gate)
        installed = _capture_compaction_connection(db, monkeypatch)
        job = asyncio.create_task(db.compact_database_async())
    else:
        owned_path = Path(db.db_path)
        _pause_native_run(db, monkeypatch, gate)
        job = asyncio.create_task(_scan(db, tmp_path))

    try:
        await gate.wait()
        with pytest.raises(refusal):
            await asyncio.wait_for(asyncio.to_thread(db.connect), _TIMEOUT)
        assert not _file_is_free(owned_path)

        await asyncio.wait_for(daemon.cleanup(), _TIMEOUT)

        assert not _file_is_free(owned_path)
        assert not db.is_connected
        if owner == "compaction":
            assert not Path(db.db_path).exists(), "Cleanup touched the unpublished file"
            assert db.is_compaction_in_progress()
        else:
            assert db.is_rust_pipeline_in_progress()
    finally:
        gate.release.set()
        if owner == "compaction":
            size = await asyncio.wait_for(job, _TIMEOUT)
            assert isinstance(size, int) and size > 0
        else:
            with pytest.raises(RustPipelineError) as caught:
                await asyncio.wait_for(job, _TIMEOUT)
            assert "native run failed" in str(caught.value)

    await _drain_executor(db)
    if owner == "compaction":
        [conn] = installed
        await _assert_compaction_connection_answers(db, conn)
    assert db.execute_query(_SELECT_FILES) == [{"path": "keep.py"}]


async def test_late_open_release_preserves_handle_installed_by_queued_compaction(
    db: DuckDBProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    db.connect()
    db.execute_query(_INSERT_KEPT_FILE)
    installed = _capture_compaction_connection(db, monkeypatch)
    gate = _Gate()
    compaction_queued = threading.Event()
    compaction: asyncio.Task[int] | None = None

    with monkeypatch.context() as patch:
        expire = _pause_connect_until_timeout(db, patch, gate)
        resolve_timeout = db._executor.resolve_timeout

        def observe_compaction_submit(operation_name: str) -> float:
            """Announce that the admitted compaction is queued behind the open."""
            if operation_name == "compact_database":
                compaction_queued.set()
            return resolve_timeout(operation_name)

        patch.setattr(db._executor, "resolve_timeout", observe_compaction_submit)
        connect = asyncio.create_task(asyncio.to_thread(db.connect))
        try:
            await gate.wait()
            compaction = asyncio.create_task(
                asyncio.to_thread(db._executor.execute_sync, db, "compact_database")
            )
            assert await asyncio.to_thread(compaction_queued.wait, _TIMEOUT)
            expire.set()
            with pytest.raises(DatabaseOperationTimeoutError) as caught:
                await asyncio.wait_for(asyncio.shield(connect), _TIMEOUT)
            assert caught.value.may_still_complete
        finally:
            expire.set()
            gate.release.set()
            tasks = [connect] if compaction is None else [connect, compaction]
            await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True), _TIMEOUT
            )
            await _drain_executor(db)

    assert compaction is not None
    assert compaction.result() > 0
    [conn] = installed
    await _assert_compaction_connection_answers(db, conn)


def _fail_schema(conn: Any, state: dict[str, Any]) -> None:
    """Inject a schema failure after the executor has opened its connection."""
    raise RuntimeError(_SCHEMA_ERROR)


def _fail_manager_load() -> None:
    """Inject an extension failure after the manager has opened its connection."""
    raise RuntimeError(_MANAGER_ERROR)


def _raise_after_connection_close(monkeypatch: pytest.MonkeyPatch) -> threading.Event:
    """Arm a secondary error without preventing a real DuckDB close."""
    armed = threading.Event()
    connect = duckdb.connect

    class CloseConnection(_ConnectionProxy):
        """Let real close release its lock before reporting an injected error."""

        def close(self) -> None:
            """Close the file, then raise only during the failing open."""
            self._conn.close()
            if armed.is_set():
                raise RuntimeError("connection close failed")

    def open_connection(
        database: str = ":memory:", *args: Any, **kwargs: Any
    ) -> CloseConnection:
        """Wrap both connections, including one opened before a forced retry."""
        return CloseConnection(connect(database, *args, **kwargs))

    monkeypatch.setattr(duckdb, "connect", open_connection)
    return armed


@pytest.mark.parametrize(
    "close_raises", [False, True], ids=["close-ok", "close-raises"]
)
@pytest.mark.parametrize("failure", ["first-schema", "forced-schema", "first-manager"])
def test_failed_open_preserves_original_error_releases_file_and_allows_retry(
    db: DuckDBProvider,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    close_raises: bool,
) -> None:
    if close_raises:
        armed = _raise_after_connection_close(monkeypatch)
    else:
        armed = threading.Event()
    if failure == "forced-schema":
        db.connect()

    with monkeypatch.context() as patch:
        if failure == "first-manager":
            patch.setattr(
                db._connection_manager, "_load_extensions", _fail_manager_load
            )
            message = _MANAGER_ERROR
        else:
            patch.setattr(db, "_executor_create_schema", _fail_schema)
            message = _SCHEMA_ERROR
        armed.set()
        try:
            with pytest.raises(RuntimeError) as caught:
                db.connect()
        finally:
            armed.clear()

    assert str(caught.value) == message
    assert _file_is_free(Path(db.db_path))
    assert db.execute_query(_SELECT_FILES) == []


def test_failed_executor_extension_load_releases_file_and_allows_retry(
    db: DuckDBProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect = duckdb.connect
    executor_thread = db._executor._db_executor.submit(threading.get_ident).result(
        timeout=_TIMEOUT
    )
    message = "executor extension load failed"

    class ExtensionConnection(_ConnectionProxy):
        """Fail only the load on the executor's own new connection."""

        def execute(self, query: str, *args: Any) -> duckdb.DuckDBPyConnection:
            """Inject the extension error without remembering the failing connection."""
            if query == "LOAD vss":
                raise RuntimeError(message)
            return self._conn.execute(query, *args)

    def open_connection(database: str = ":memory:", *args: Any, **kwargs: Any) -> Any:
        """Leave the manager's extension initialization untouched."""
        conn = connect(database, *args, **kwargs)
        if threading.get_ident() == executor_thread and database == str(db.db_path):
            return ExtensionConnection(conn)
        return conn

    gc_enabled = gc.isenabled()
    gc.disable()
    try:
        with monkeypatch.context() as patch:
            patch.setattr(duckdb, "connect", open_connection)
            with pytest.raises(RuntimeError) as caught:
                db.connect()

        assert str(caught.value) == message
        assert _file_is_free(Path(db.db_path)), "Release must not depend on cyclic GC"
    finally:
        if gc_enabled:
            gc.enable()
        gc.collect()

    assert db.execute_query(_SELECT_FILES) == []


async def test_daemon_cleanup_releases_file_after_failed_manager_reopen(
    tmp_path: Path, db: DuckDBProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    daemon = _daemon_with_provider(tmp_path, db)
    db.connect()

    with monkeypatch.context() as patch:
        patch.setattr(db._connection_manager, "_load_extensions", _fail_manager_load)
        with pytest.raises(RuntimeError) as caught:
            db.connect()

    assert str(caught.value) == _MANAGER_ERROR
    path = Path(db.db_path)
    assert not _file_is_free(path), "Failed reopen dropped existing ownership"

    await asyncio.wait_for(daemon.cleanup(), _TIMEOUT)

    assert _file_is_free(path)


@pytest.mark.parametrize("failure", ["schema-error", "timeout"])
async def test_failed_forced_open_does_not_discard_an_existing_transaction(
    db: DuckDBProvider, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    db.connect()
    db.begin_transaction()
    db.execute_query(_INSERT_KEPT_FILE)
    gate = _Gate()

    with monkeypatch.context() as patch:
        try:
            if failure == "timeout":
                expire = _pause_connect_until_timeout(db, patch, gate)
                expire.set()
                with pytest.raises(DatabaseOperationTimeoutError) as caught_timeout:
                    await asyncio.wait_for(asyncio.to_thread(db.connect), _TIMEOUT)
                assert caught_timeout.value.may_still_complete
            else:
                patch.setattr(db, "_executor_create_schema", _fail_schema)
                with pytest.raises(RuntimeError) as caught_failure:
                    db.connect()
                assert str(caught_failure.value) == _SCHEMA_ERROR
        finally:
            gate.release.set()
            await _drain_executor(db)

    db.commit_transaction()
    await asyncio.wait_for(asyncio.to_thread(db.close), _TIMEOUT)

    with duckdb.connect(str(db.db_path)) as conn:
        assert conn.execute(_SELECT_FILES).fetchall() == [("keep.py",)]


@pytest.mark.parametrize("named", [False, True], ids=["plain", "named"])
@pytest.mark.parametrize("failure", ["schema-error", "timeout"])
async def test_failed_forced_open_preserves_in_memory_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, named: bool, failure: str
) -> None:
    path = f":memory:{tmp_path.name}.db" if named else ":memory:"
    db = DuckDBProvider(path, base_directory=tmp_path)
    gate = _Gate()
    try:
        db.connect()
        db.execute_query(_INSERT_KEPT_FILE)

        with monkeypatch.context() as patch:
            try:
                if failure == "timeout":
                    expire = _pause_connect_until_timeout(db, patch, gate)
                    expire.set()
                    with pytest.raises(DatabaseOperationTimeoutError) as caught_timeout:
                        await asyncio.wait_for(asyncio.to_thread(db.connect), _TIMEOUT)
                    assert caught_timeout.value.may_still_complete
                else:
                    patch.setattr(db, "_executor_create_schema", _fail_schema)
                    with pytest.raises(RuntimeError) as caught_failure:
                        db.connect()
                    assert str(caught_failure.value) == _SCHEMA_ERROR
            finally:
                gate.release.set()
                await _drain_executor(db)

        assert db.execute_query(_SELECT_FILES) == [{"path": "keep.py"}]
    finally:
        await asyncio.wait_for(asyncio.to_thread(db.close), _TIMEOUT)
