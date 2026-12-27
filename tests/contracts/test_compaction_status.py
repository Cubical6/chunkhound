"""Exercise compaction observability through real database and daemon surfaces."""

import asyncio
import io
import json
import threading
from collections.abc import Callable, Iterator
from concurrent.futures.process import BrokenProcessPool
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from loguru import logger

from chunkhound.api.cli.utils.rich_output import default_sink_filter
from chunkhound.core.config.config import Config
from chunkhound.core.exceptions import DiskUsageLimitExceededError, RustPipelineError
from chunkhound.core.models import File
from chunkhound.core.types.common import FilePath, Language
from chunkhound.database_factory import create_services
from chunkhound.mcp_server.base import MCPServerBase
from chunkhound.mcp_server.tools import daemon_status_impl
from chunkhound.providers.database.duckdb_provider import DuckDBProvider
from chunkhound.providers.database.serial_executor import (
    DatabaseCompactionInProgressError,
    DatabaseOperationTimeoutError,
    DatabaseTemporarilyUnavailableError,
)
from chunkhound.services import rust_pipeline_runner


class _Server(MCPServerBase):
    """Expose the status tool without starting a transport."""

    def _register_tools(self) -> None:
        pass

    async def run(self) -> None:
        pass


@pytest.fixture
def server(tmp_path: Path) -> Iterator[_Server]:
    """Provide a server with a real, file-backed database."""
    root = tmp_path / "project"
    root.mkdir()
    db_path = tmp_path / "db" / "chunks.db"
    config = Config(
        skip_layers={"env", "global", "local_config", "config_file"},
        database={
            "path": db_path.parent,
            "provider": "duckdb",
            "fragmentation_threshold_pct": 1000.0,
        },
        target_dir=root,
    )
    server = _Server(config)
    services = create_services(db_path, config)
    server.services = services
    services.provider.connect()
    try:
        yield server
    finally:
        services.provider.disconnect()


@pytest.fixture
def database(server: _Server) -> DuckDBProvider:
    """Expose the database's native compaction operations."""
    assert server.services is not None
    provider = server.services.provider
    assert isinstance(provider, DuckDBProvider)
    return provider


@pytest.fixture
def default_log() -> Iterator[io.StringIO]:
    """Capture what the default CLI and daemon log filter allows through."""
    output = io.StringIO()
    sink = logger.add(
        output, level="INFO", filter=default_sink_filter, format="{level}|{message}"
    )
    try:
        yield output
    finally:
        logger.remove(sink)


async def _compaction_status(server: _Server) -> dict[str, Any]:
    """Read and serialize the payload as a status client would."""
    status = await daemon_status_impl(server._scan_progress_for_tool("daemon_status"))
    return json.loads(json.dumps(status))["scan_progress"]["compaction"]


@pytest.mark.asyncio
async def test_daemon_status_without_compaction_capability(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = SimpleNamespace(rust_pipeline_status=lambda: None)
    monkeypatch.setattr(server, "services", SimpleNamespace(provider=provider))
    assert await _compaction_status(server) == {"last": None, "last_failure": None}


@pytest.mark.asyncio
async def test_daemon_status_retains_compaction_failure_after_success(
    server: _Server,
    database: DuckDBProvider,
    default_log: io.StringIO,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CHUNKHOUND_MCP_MODE", "1")
    assert await _compaction_status(server) == {"last": None, "last_failure": None}
    copy_error = RuntimeError("simulated copy failure")

    def fail_copy(*args: object) -> None:
        raise copy_error

    with monkeypatch.context() as patch:
        patch.setattr(database, "_compact_copy_data", fail_copy)
        with pytest.raises(RuntimeError, match="simulated copy failure") as raised:
            await database.compact_database_async()
    assert raised.value is copy_error
    failed = await _compaction_status(server)
    failure = failed["last_failure"]
    assert failed["last"] == failure
    assert failure["outcome"] == "failed"
    assert failure["runner"] == "python"
    assert failure["reason"] == "simulated copy failure"
    failed_at = datetime.fromisoformat(failure["timestamp"])
    assert failed_at.utcoffset() == timedelta(0)

    assert server.services is not None
    result = await server.services.indexing_coordinator.compact_database_with_metrics()
    assert result["status"] == "success"
    succeeded = await _compaction_status(server)
    last = succeeded["last"]
    assert last["outcome"] == "completed"
    assert last["runner"] == "python"
    assert last["size_before"] > 0
    assert last["size_after"] == Path(database.db_path).stat().st_size
    assert datetime.fromisoformat(last["timestamp"]) >= failed_at
    assert succeeded["last_failure"] == failure

    assert database.compact_if_needed() is False
    skipped = await _compaction_status(server)
    assert skipped["last"]["outcome"] == "skipped"
    assert skipped["last_failure"] == failure

    output = default_log.getvalue()
    assert output.count("ERROR|Compaction failed (python): simulated copy failure") == 1
    assert output.count("INFO|Compaction complete:") == 1


@pytest.mark.asyncio
async def test_repeated_threshold_skip_passes_default_filter_once(
    server: _Server,
    database: DuckDBProvider,
    default_log: io.StringIO,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CHUNKHOUND_MCP_MODE", "1")
    logger.info("ordinary info must stay filtered")
    assert database.compact_if_needed() is False
    assert await database.compact_if_needed_async() is False
    status = await _compaction_status(server)
    assert status["last"]["outcome"] == "skipped"
    assert status["last"]["reason"] == "Below fragmentation threshold"
    assert status["last_failure"] is None
    output = default_log.getvalue()
    assert (
        output.count("INFO|Compaction skipped (python): Below fragmentation threshold")
        == 1
    )
    assert "ordinary info must stay filtered" not in output


@pytest.mark.asyncio
async def test_disabled_auto_compaction_reports_a_distinct_skip(
    server: _Server, database: DuckDBProvider, default_log: io.StringIO
) -> None:
    assert database.config is not None
    database.config.fragmentation_threshold_pct = None

    assert database.compact_if_needed() is False
    status = await _compaction_status(server)
    assert status["last"]["outcome"] == "skipped"
    assert status["last"]["runner"] == "python"
    assert status["last"]["reason"] == "Auto-compaction disabled"
    assert status["last_failure"] is None
    output = default_log.getvalue()
    assert "INFO|Compaction skipped (python): Auto-compaction disabled" in output


@pytest.mark.asyncio
async def test_open_transaction_and_shutdown_skip_compaction(
    server: _Server, database: DuckDBProvider
) -> None:
    database.begin_transaction()
    try:
        assert database.compact_if_needed() is False
        status = await _compaction_status(server)
        assert status["last"]["outcome"] == "skipped"
        assert status["last"]["reason"] == "Open transaction"
    finally:
        database.rollback_transaction()

    database.refuse_new_compactions()
    with pytest.raises(
        DatabaseTemporarilyUnavailableError, match="refused during shutdown"
    ):
        await database.compact_database_async()
    status = await _compaction_status(server)
    assert status["last"]["outcome"] == "skipped"
    assert "shutdown" in status["last"]["reason"]
    assert status["last_failure"] is None


@pytest.mark.asyncio
async def test_failed_sampled_measurement_does_not_fail_write(
    server: _Server, database: DuckDBProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_measurement(*args: object) -> float:
        raise RuntimeError("cannot measure fragmentation")

    monkeypatch.setattr(database, "_executor_measure_fragmentation", fail_measurement)
    monkeypatch.setattr("random.randint", lambda low, high: low)
    file_id = database.insert_file(
        File(
            path=FilePath("sample.py"),
            mtime=0.0,
            size_bytes=1,
            language=Language.PYTHON,
        )
    )
    assert file_id > 0
    status = await _compaction_status(server)
    assert status["last"] == status["last_failure"]
    assert status["last"]["outcome"] == "failed"
    assert status["last"]["reason"] == "cannot measure fragmentation"


@pytest.mark.asyncio
@pytest.mark.parametrize("may_still_complete", [False, True], ids=["queued", "running"])
async def test_compaction_timeout_only_reports_a_skip_if_cancelled(
    server: _Server,
    database: DuckDBProvider,
    default_log: io.StringIO,
    monkeypatch: pytest.MonkeyPatch,
    may_still_complete: bool,
) -> None:
    entered = threading.Event()
    release = threading.Event()
    resolve_timeout = database._executor.resolve_timeout
    held_method = (
        "_executor_measure_fragmentation"
        if may_still_complete
        else "_executor_execute_query"
    )
    execute = getattr(database, held_method)

    def hold_operation(*args: Any) -> Any:
        """Keep the executor occupied until the caller observes the timeout."""
        entered.set()
        assert release.wait(timeout=20), "timed out waiting for the caller"
        return execute(*args)

    def compaction_timeout(operation: str) -> float:
        """Start the deadline once the intended operation holds the executor."""
        if operation != "compact_if_needed":
            return resolve_timeout(operation)
        assert entered.wait(timeout=10), "executor never entered the held operation"
        return 0.01

    monkeypatch.setattr(database, held_method, hold_operation)
    monkeypatch.setattr(database._executor, "resolve_timeout", compaction_timeout)
    blocker = None
    if not may_still_complete:
        blocker = asyncio.create_task(
            asyncio.to_thread(database.execute_query, "SELECT 1")
        )
    try:
        if blocker is not None:
            assert await asyncio.to_thread(entered.wait, 10), "query never started"
        with pytest.raises(DatabaseOperationTimeoutError, match="timed out") as raised:
            await asyncio.to_thread(database.compact_if_needed)
        assert raised.value.may_still_complete is may_still_complete
        status = await _compaction_status(server)
        reason = str(raised.value)
        log_line = f"INFO|Compaction skipped (python): {reason}"
        if may_still_complete:
            assert status == {"last": None, "last_failure": None}
            assert log_line not in default_log.getvalue()
        else:
            assert status["last"]["outcome"] == "skipped"
            assert status["last"]["runner"] == "python"
            assert status["last"]["reason"] == reason
            assert status["last_failure"] is None
            assert log_line in default_log.getvalue()
    finally:
        release.set()
        if blocker is not None:
            await asyncio.wait_for(blocker, timeout=10)

    await asyncio.to_thread(database.execute_query, "SELECT 1")
    final = await _compaction_status(server)
    if may_still_complete:
        assert final["last"]["reason"] == "Below fragmentation threshold"
    else:
        assert final == status


@pytest.mark.asyncio
async def test_daemon_status_returns_while_python_compaction_owns_file(
    server: _Server, database: DuckDBProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    copy = database._compact_copy_data
    copying = threading.Event()
    release = threading.Event()

    def hold_copy(backup: Path, staged: Path, state: dict[str, Any]) -> None:
        copying.set()
        assert release.wait(timeout=20), "timed out waiting for status read"
        copy(backup, staged, state)

    assert database.compact_if_needed() is False
    before = await _compaction_status(server)
    assert before["last"]["reason"] == "Below fragmentation threshold"
    monkeypatch.setattr(database, "_compact_copy_data", hold_copy)
    task = asyncio.create_task(database.compact_database_async())
    try:
        assert await asyncio.to_thread(copying.wait, 10), "compaction never started"
        status = await asyncio.wait_for(
            asyncio.to_thread(lambda: asyncio.run(_compaction_status(server))),
            timeout=5,
        )
        assert status == before
        assert not task.done()
        with pytest.raises(DatabaseCompactionInProgressError):
            await database.compact_if_needed_async()
        status = await _compaction_status(server)
        assert status["last"]["outcome"] == "skipped"
        assert "in progress" in status["last"]["reason"]
    finally:
        release.set()
        await asyncio.wait_for(task, timeout=30)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("native_case", "outcome", "reason", "scan_status"),
    [
        ("compacted", "completed", None, "success"),
        ("copy_failed", "failed", "native copy failed", "error"),
        ("not_needed", "skipped", "Compaction not needed", "success"),
        (
            "disk_limit",
            "skipped",
            "Database disk usage limit reached",
            "disk_limit_exceeded",
        ),
    ],
)
async def test_rust_outcome_without_progress_survives_batch_boundary(
    server: _Server,
    database: DuckDBProvider,
    default_log: io.StringIO,
    monkeypatch: pytest.MonkeyPatch,
    native_case: str,
    outcome: str,
    reason: str | None,
    scan_status: str,
) -> None:
    assert server.services is not None
    coordinator = server.services.indexing_coordinator
    root = database.get_base_directory()
    (root / "sample.py").write_text("x = 1\n", encoding="utf-8")
    assert coordinator.progress is None

    async def run_native(
        files: list[tuple[Path, str | None]],
        *,
        progress_callback: Callable[[str, int, int], None],
        **kwargs: object,
    ) -> dict[str, Any]:
        if native_case in ("compacted", "copy_failed"):
            progress_callback("write-compact", 0, 1)
            if native_case == "copy_failed":
                raise RuntimeError("native copy failed")
            logger.bind(rust_native=True).info("compaction: complete")
        else:
            progress_callback("write-index", 0, 1)
        progress_callback("write-done", 1, 1)
        if native_case == "disk_limit":
            logger.bind(rust_native=True).info(
                "[store] skipping compaction after disk-limit trip; "
                "rebuilding HNSW indexes only"
            )
            error = DiskUsageLimitExceededError(current_size_mb=3, limit_mb=2)
            return {"errors": [error.to_error_dict()]}
        return {"total_files": 1}

    monkeypatch.setattr(rust_pipeline_runner, "run_rust_pipeline", run_native)
    result = await coordinator.process_directory(root, patterns=["*.py"])
    assert result["status"] == scan_status
    status = await _compaction_status(server)
    assert status["last"]["outcome"] == outcome
    assert status["last"]["runner"] == "rust"
    assert status["last"]["reason"] == reason
    assert status["last_failure"] == (status["last"] if outcome == "failed" else None)
    if outcome == "completed":
        assert status["last"]["size_before"] > 0
        assert status["last"]["size_after"] == Path(database.db_path).stat().st_size

    boundary = await coordinator.compact_database_with_metrics()
    assert boundary == {"status": "skipped", "reason": "Rust pipeline owns compaction"}
    assert await _compaction_status(server) == status
    output = default_log.getvalue()
    assert "compaction: complete" not in output
    assert "skipping compaction after disk-limit trip" not in output
    outcomes = [
        line
        for line in output.splitlines()
        if line.startswith(("INFO|Compaction ", "ERROR|Compaction "))
    ]
    assert len(outcomes) == 1


@pytest.mark.asyncio
async def test_rust_compaction_completed_before_parse_worker_failure(
    server: _Server,
    database: DuckDBProvider,
    default_log: io.StringIO,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = database.get_base_directory()
    source = root / "sample.py"
    source.write_text("x = 1\n", encoding="utf-8")
    worker_error = BrokenProcessPool("parse worker died")
    pipeline_error = RustPipelineError(reason=str(worker_error), transient=True)
    stored_size = 0

    async def run_native(
        _files: list[tuple[Path, str | None]],
        *,
        db_path: Path,
        progress_callback: Callable[[str, int, int], None],
        **kwargs: object,
    ) -> dict[str, Any]:
        """Report a finished store before relaying the parsing failure."""
        nonlocal stored_size
        stored_size = db_path.stat().st_size
        progress_callback("write-compact", 0, 1)
        logger.bind(rust_native=True).info("compaction: complete")
        progress_callback("write-done", 1, 1)
        raise pipeline_error from worker_error

    monkeypatch.setattr(rust_pipeline_runner, "run_rust_pipeline", run_native)
    with pytest.raises(RustPipelineError) as raised:
        await rust_pipeline_runner.run_rust_indexing_phase(
            db=database,
            config=server.config,
            embedding_provider=None,
            progress=None,
            files_to_process=[(source, None)],
            project_root=root,
            cleanup_scope=None,
            force_reindex=False,
            do_cleanup=False,
            diff_task=None,
            parse_task=None,
        )
    assert raised.value is pipeline_error
    assert raised.value.__cause__ is worker_error
    status = await _compaction_status(server)
    last = status["last"]
    assert last["outcome"] == "completed"
    assert last["runner"] == "rust"
    assert last["size_before"] == last["size_after"] == stored_size > 0
    assert status["last_failure"] is None
    output = default_log.getvalue()
    assert output.count("INFO|Compaction complete:") == 1
    assert "compaction: complete" not in output


@pytest.mark.asyncio
async def test_preflight_disk_limit_records_compaction_skip(
    server: _Server, database: DuckDBProvider
) -> None:
    assert server.services is not None
    server.config.database.max_disk_usage_mb = 0.0
    root = database.get_base_directory()
    (root / "sample.py").write_text("x = 1\n", encoding="utf-8")
    result = await server.services.indexing_coordinator.process_directory(
        root, patterns=["*.py"]
    )
    assert result["status"] == "disk_limit_exceeded"
    status = await _compaction_status(server)
    assert status["last"]["outcome"] == "skipped"
    assert status["last"]["runner"] == "rust"
    assert status["last"]["reason"] == result["error"]
    assert status["last_failure"] is None
