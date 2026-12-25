"""Verify that an MCP startup scan can retry without releasing a busy database.

Use a real on-disk compaction to exercise refusals before and after the
incremental precheck, including a read that times out in the database queue.
"""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from threading import Event, Thread
from typing import Any
from unittest.mock import patch

import pytest

from chunkhound.core.config.config import Config
from chunkhound.core.exceptions import DatabaseError
from chunkhound.database_factory import create_services
from chunkhound.mcp_server.base import MCPServerBase
from chunkhound.providers.database import serial_executor
from chunkhound.providers.database.duckdb_provider import DuckDBProvider
from chunkhound.services import indexing_coordinator
from chunkhound.services.directory_indexing_service import DirectoryIndexingError
from chunkhound.services.rust_incremental_precheck import RustRunPlan
from chunkhound.utils import work_lock
from tests.contracts.pipeline_harness import disconnect_registry_db

_WAIT_SECONDS = 30
_READ_TIMEOUT_SECONDS = 0.05


class _ScanServer(MCPServerBase):
    """Use startup scan behavior without starting a transport."""

    _INITIAL_SCAN_RETRY_DELAYS_SECONDS = (0.0, 0.0)

    def _register_tools(self) -> None:
        pass

    async def run(self) -> None:
        """Leave transport startup to production subclasses."""


@dataclass
class _ChangedIndex:
    """Keep the scan workload and its real database together."""

    server: _ScanServer
    provider: DuckDBProvider
    project: Path


def _symbols(provider: DuckDBProvider) -> set[str]:
    """Read the symbols a scan has committed to the index."""
    rows = provider.execute_query("SELECT symbol FROM chunks")
    return {row["symbol"] for row in rows}


@pytest.fixture
async def changed_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_ChangedIndex]:
    """Index a source file and change it before the test's startup scan."""
    monkeypatch.setattr(serial_executor, "COMPACT_SAMPLE_INTERVAL", 0)
    project = tmp_path / "project"
    project.mkdir()
    source = project / "sample.py"
    source.write_text("def old_symbol():\n    return 1\n", encoding="utf-8")
    db_path = tmp_path / "db"
    config = Config(
        target_dir=project,
        database={"provider": "duckdb", "path": str(db_path)},
        embeddings_disabled=True,
    )
    try:
        server = _ScanServer(config)
        server.services = create_services(db_path, config)
        provider = server.services.provider
        assert isinstance(provider, DuckDBProvider)
        await server._run_directory_scan(project, trigger="seed")
        assert "old_symbol" in _symbols(provider)
        source.write_text("def new_symbol():\n    return 200\n", encoding="utf-8")
        yield _ChangedIndex(server, provider, project)
    finally:
        disconnect_registry_db()


class _HeldCompaction:
    """Hold a real rebuild at the point where it owns the database file."""

    def __init__(
        self, provider: DuckDBProvider, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._copying = Event()
        self._resume = Event()
        self._compacted_size: int | None = None
        copy_data = provider._compact_copy_data

        def pause_copy(backup: Path, compacted: Path, state: dict[str, Any]) -> None:
            """Signal ownership before waiting to finish the copy."""
            self._copying.set()
            assert self._resume.wait(_WAIT_SECONDS), "compaction was not released"
            copy_data(backup, compacted, state)

        def compact() -> None:
            self._compacted_size = provider.compact_database()

        monkeypatch.setattr(provider, "_compact_copy_data", pause_copy)
        self.thread = Thread(target=compact, daemon=True)

    def wait_until_copying(self) -> None:
        """Wait for compaction to reach its copy phase."""
        assert self._copying.wait(_WAIT_SECONDS), "compaction did not start copying"

    def finish(self) -> None:
        """Release and join the compaction if it was started."""
        self._resume.set()
        if self.thread.ident is None:
            return
        self.thread.join(_WAIT_SECONDS)
        assert not self.thread.is_alive(), "compaction did not finish"
        assert self._compacted_size, "compaction did not succeed"


@pytest.mark.parametrize("moment", ["precheck", "handoff", "handoff_ends"])
async def test_initial_scan_retries_after_compaction(
    changed_index: _ChangedIndex, monkeypatch: pytest.MonkeyPatch, moment: str
) -> None:
    server = changed_index.server
    provider = changed_index.provider
    project = changed_index.project
    compaction = _HeldCompaction(provider, monkeypatch)
    plan = indexing_coordinator.plan_rust_run
    release = provider.release_for_rust_pipeline
    scan = server._run_directory_scan
    attempts = 0
    failures: list[DirectoryIndexingError] = []
    released_while_compacting = False

    async def plan_with_compaction(*args: Any, **kwargs: Any) -> RustRunPlan:
        """Start the rebuild on the chosen side of the real precheck."""
        if attempts == 1 and moment == "precheck":
            compaction.thread.start()
            compaction.wait_until_copying()
        result = await plan(*args, **kwargs)
        if attempts == 1 and moment != "precheck":
            compaction.thread.start()
            compaction.wait_until_copying()
        return result

    def observe_release() -> None:
        """Record an unsafe release and optionally end compaction as it fails."""
        nonlocal released_while_compacting
        if not provider.is_compaction_in_progress():
            release()
            return
        released_while_compacting = True
        try:
            release()
        finally:
            if moment == "handoff_ends":
                compaction.finish()

    async def scan_and_unblock_retry(*args: Any, **kwargs: Any) -> bool:
        """Keep compaction running until the retry starts."""
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            assert not provider.is_rust_pipeline_in_progress()
            compaction.finish()
        try:
            return await scan(*args, **kwargs)
        except DirectoryIndexingError as error:
            failures.append(error)
            raise

    monkeypatch.setattr(indexing_coordinator, "plan_rust_run", plan_with_compaction)
    monkeypatch.setattr(provider, "release_for_rust_pipeline", observe_release)
    monkeypatch.setattr(server, "_run_directory_scan", scan_and_unblock_retry)
    try:
        await server._run_initial_scan_with_retry(project)
        assert attempts == 2
        (failure,) = failures
        assert failure.transient is True
        assert "Database compaction in progress" in str(failure)
        assert not released_while_compacting
        symbols = _symbols(provider)
        assert "new_symbol" in symbols
        assert "old_symbol" not in symbols
        assert server._scan_progress["scan_error"] is None
    finally:
        compaction.finish()


@pytest.mark.parametrize("with_compaction", [True, False])
async def test_precheck_timeout_is_transient_only_during_compaction(
    changed_index: _ChangedIndex,
    monkeypatch: pytest.MonkeyPatch,
    with_compaction: bool,
) -> None:
    provider = changed_index.provider
    compaction = _HeldCompaction(provider, monkeypatch)
    executor = provider._executor
    resolve_timeout = executor.resolve_timeout
    compaction_queued = Event()
    unblock_worker = Event()

    def timeout_after_submit(operation: str) -> float:
        """Order submissions before letting the database worker start compaction."""
        timeout = resolve_timeout(operation)
        if operation == "compact_database":
            compaction_queued.set()
        if operation == "execute_query" and with_compaction:
            unblock_worker.set()
            compaction.wait_until_copying()
        return timeout

    monkeypatch.setattr(executor, "resolve_timeout", timeout_after_submit)
    blocker = executor._db_executor.submit(unblock_worker.wait, _WAIT_SECONDS)
    try:
        if with_compaction:
            compaction.thread.start()
            assert compaction_queued.wait(_WAIT_SECONDS), "compaction was not queued"
        with monkeypatch.context() as short_timeout:
            short_timeout.setattr(
                executor, "_execute_timeout_seconds", _READ_TIMEOUT_SECONDS
            )
            with pytest.raises(
                DirectoryIndexingError, match="execute_query.*timed out"
            ) as failure:
                await changed_index.server._run_directory_scan(
                    changed_index.project, trigger="initial"
                )
        assert provider.is_compaction_in_progress() is with_compaction
        assert failure.value.transient is with_compaction
    finally:
        unblock_worker.set()
        try:
            compaction.finish()
        finally:
            assert blocker.result(timeout=_WAIT_SECONDS), "worker was not released"


async def test_running_precheck_timeout_is_not_transient_when_compaction_starts(
    changed_index: _ChangedIndex, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = changed_index.provider
    compaction = _HeldCompaction(provider, monkeypatch)
    executor = provider._executor
    resolve_timeout = executor.resolve_timeout
    execute_query = provider._executor_execute_query
    plan = indexing_coordinator.plan_rust_run
    read_started = Event()
    unblock_read = Event()
    compaction_queued = Event()

    def hold_read(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        """Keep the submitted read running on the database worker."""
        read_started.set()
        assert unblock_read.wait(_WAIT_SECONDS), "read was not released"
        return execute_query(*args, **kwargs)

    def timeout_after_submit(operation: str) -> float:
        """Start the read's timeout only after compaction queues behind it."""
        if operation == "compact_database":
            compaction_queued.set()
        if operation != "execute_query":
            return resolve_timeout(operation)
        assert read_started.wait(_WAIT_SECONDS), "precheck read did not start"
        compaction.thread.start()
        assert compaction_queued.wait(_WAIT_SECONDS), "compaction was not queued"
        return _READ_TIMEOUT_SECONDS

    async def plan_with_compaction(*args: Any, **kwargs: Any) -> RustRunPlan:
        """Let compaction take over before the coordinator sees the timeout."""
        try:
            return await plan(*args, **kwargs)
        except serial_executor.DatabaseOperationTimeoutError as error:
            assert error.may_still_complete is True
            unblock_read.set()
            compaction.wait_until_copying()
            raise

    monkeypatch.setattr(provider, "_executor_execute_query", hold_read)
    monkeypatch.setattr(executor, "resolve_timeout", timeout_after_submit)
    monkeypatch.setattr(indexing_coordinator, "plan_rust_run", plan_with_compaction)
    try:
        with pytest.raises(
            DirectoryIndexingError, match="execute_query.*timed out"
        ) as failure:
            await changed_index.server._run_directory_scan(
                changed_index.project, trigger="initial"
            )
        assert provider.is_compaction_in_progress()
        assert failure.value.transient is False
    finally:
        unblock_read.set()
        compaction.finish()


async def test_shutdown_refusal_is_not_transient(
    changed_index: _ChangedIndex, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with monkeypatch.context() as shutdown:
        shutdown.setattr(work_lock, "_lock", None)
        shutdown.setattr(work_lock, "_closed", False)
        work_lock.configure(tmp_path / "work.lock")
        assert work_lock.close_if_idle()
        with pytest.raises(DirectoryIndexingError, match="shutting down") as failure:
            await changed_index.server._run_initial_scan_with_retry(
                changed_index.project
            )
    assert failure.value.transient is False


async def test_scan_refused_by_another_rust_run_is_transient(
    changed_index: _ChangedIndex,
) -> None:
    provider = changed_index.provider
    provider.set_rust_pipeline_in_progress(True)
    try:
        with pytest.raises(
            DirectoryIndexingError, match="Rust indexing pipeline owns"
        ) as failure:
            await changed_index.server._run_directory_scan(
                changed_index.project, trigger="initial"
            )
        assert failure.value.transient is True
    finally:
        provider.set_rust_pipeline_in_progress(False)


async def test_release_failure_without_compaction_is_not_transient(
    changed_index: _ChangedIndex,
) -> None:
    release_error = DatabaseError(
        operation="release_for_rust_pipeline", reason="failed to close a connection"
    )
    with (
        patch.object(
            changed_index.provider,
            "release_for_rust_pipeline",
            side_effect=release_error,
        ),
        pytest.raises(DirectoryIndexingError, match="failed to close") as failure,
    ):
        await changed_index.server._run_initial_scan_with_retry(changed_index.project)
    assert failure.value.transient is False
