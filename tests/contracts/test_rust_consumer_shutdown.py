"""Exercise Rust consumer shutdown at the native and daemon boundaries."""

import asyncio
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from loguru import logger

from chunkhound.core.config.config import Config
from chunkhound.daemon.server import ChunkHoundDaemon
from chunkhound.database_factory import create_services
from chunkhound.providers.database.serial_executor import (
    DatabaseTemporarilyUnavailableError,
)
from chunkhound.registry import ProviderRegistry
from chunkhound.services import rust_handover
from chunkhound.services.indexing_coordinator import DiscoveryResult
from chunkhound.services.realtime import rust_consumer as realtime_rust
from chunkhound.services.realtime.service import RealtimeIndexingService
from chunkhound.utils import work_lock

pytest.importorskip("chunkhound_native")

_TIMEOUT = 10.0


@pytest.fixture
def daemon_env(tmp_path: Path):
    """Use a real provider and service without starting the transport or watcher."""
    root = tmp_path / "project"
    root.mkdir()
    config = Config(
        skip_layers={"env", "global", "local_config", "config_file"},
        target_dir=root,
        database={"path": tmp_path / "db", "provider": "duckdb"},
        indexing={"realtime_backend": "watchdog", "realtime_consumer": "rust"},
        embeddings_disabled=True,
    )
    services = create_services(
        config.database.get_db_path(), config, registry=ProviderRegistry()
    )
    provider = services.provider
    provider.connect()
    daemon = ChunkHoundDaemon(config, None, str(tmp_path / "socket"), root)
    service = RealtimeIndexingService(services, config)
    daemon.services = services
    daemon.realtime_indexing = service
    try:
        yield root, daemon, service, provider
    finally:
        if provider.is_connected:
            provider.disconnect()


@pytest.mark.parametrize(
    ("event_type", "terminal_outcome"),
    [("modified", "cancelled"), ("dir_created", "done")],
)
def test_native_stop_is_confirmed_before_waiting_callback_returns(
    daemon_env, monkeypatch, event_type, terminal_outcome
):
    root, _daemon, service, provider = daemon_env
    folder = root / "sub"
    folder.mkdir()
    target = folder / "waiting.py"
    target.write_text("waiting = True\n")
    waiting = threading.Event()
    stop_entered = threading.Event()
    allow_native_stop = threading.Event()
    reached_stop_boundary = threading.Event()
    callback_returned = threading.Event()
    stop_calls: list[None] = []
    condition = rust_handover._exclusion_for(provider).changed
    original_wait = condition.wait
    consumer = realtime_rust.RustRealtimeConsumer(
        services=service.services,
        config=service.config,
        project_root=root,
        folder_discovery=lambda directory: DiscoveryResult([target]),
        max_files=1,
    )
    build_native = consumer._build_native
    callback_name = "_discover_folder" if event_type == "dir_created" else "_run_batch"
    callback = getattr(consumer, callback_name)

    def observe_admission_wait(timeout: float | None = None) -> bool:
        waiting.set()
        return original_wait(timeout)

    def observe_callback(arg: Any) -> Any:
        try:
            return callback(arg)
        finally:
            callback_returned.set()
            reached_stop_boundary.set()

    class GatedNativeStop:
        """Delay the call that actually sets the native stopping flag."""

        def __init__(self) -> None:
            self.native = build_native()

        def __getattr__(self, name: str) -> Any:
            return getattr(self.native, name)

        def stop(self) -> None:
            stop_calls.append(None)
            stop_entered.set()
            assert allow_native_stop.wait(_TIMEOUT)
            self.native.stop()

        def status(self) -> dict:
            status = self.native.status()
            if stop_entered.is_set():
                reached_stop_boundary.set()
            return status

    monkeypatch.setattr(condition, "wait", observe_admission_wait)
    monkeypatch.setattr(consumer, callback_name, observe_callback)
    monkeypatch.setattr(consumer, "_build_native", GatedNativeStop)
    provider._executor.set_compaction_in_progress(True)
    consumer.start()
    try:
        path = folder if event_type == "dir_created" else target
        assert consumer.submit_event(event_type, path) == (True, None)
        assert waiting.wait(_TIMEOUT)

        consumer.request_stop()

        assert stop_entered.wait(_TIMEOUT)
        assert reached_stop_boundary.wait(_TIMEOUT)
        assert not callback_returned.is_set()
    finally:
        allow_native_stop.set()
        try:
            assert consumer.stop(_TIMEOUT)
        finally:
            provider._executor.set_compaction_in_progress(False)

    status = consumer.status()
    assert status["last_batch_outcome"] == terminal_outcome
    assert stop_calls == [None]
    assert status["failed_paths"] == []
    assert status["last_error"] is None
    assert provider.get_file_by_path(str(target)) is None


async def test_quiesce_refusal_survives_realtime_start_reset(daemon_env, monkeypatch):
    root, daemon, service, _provider = daemon_env

    class ReadyMonitor:
        """Publish readiness without opening a filesystem watcher."""

        backend_name = "watchdog"

        async def start(self, path: Path, loop: asyncio.AbstractEventLoop) -> None:
            service.monitoring_ready.set()

        async def stop(self) -> None:
            pass

        def get_health(self) -> dict:
            return {}

    def unexpected_consumer(**kwargs: Any) -> None:
        pytest.fail("A Rust consumer started after quiesce")

    monkeypatch.setattr(service, "_build_monitor_adapter", ReadyMonitor)
    monkeypatch.setattr(realtime_rust, "RustRealtimeConsumer", unexpected_consumer)
    service._stopping = True
    daemon._quiesce_database_work()

    try:
        await asyncio.wait_for(service.start(root), _TIMEOUT)

        assert not service._stopping
        assert service.monitoring_ready.is_set()
        assert service.rust_consumer is None
    finally:
        await asyncio.wait_for(service.stop(), _TIMEOUT)


async def test_quiesce_cancels_running_batch_and_drain_outlasts_stop_timeout(
    daemon_env, tmp_path, monkeypatch
):
    root, daemon, service, provider = daemon_env
    native = sys.modules["chunkhound_native"]
    target = root / "in_flight.py"
    late = root / "later.py"
    target.write_text("in_flight = True\n")
    late.write_text("later = True\n")
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    reconnecting = asyncio.Event()
    drain_checked_reconnect = asyncio.Event()
    release_native = threading.Event()
    release_reconnect = threading.Event()
    native_unwound = threading.Event()
    tokens: list[Any] = []
    connect = provider.connect
    owns_database = service.rust_consumer_owns_database

    def observe_drain_ownership() -> bool:
        if reconnecting.is_set():
            drain_checked_reconnect.set()
        return owns_database()

    def blocked_native_run(**kwargs: Any) -> None:
        token = kwargs["cancellation_token"]
        tokens.append(token)
        loop.call_soon_threadsafe(entered.set)
        assert release_native.wait(_TIMEOUT)
        native_unwound.set()
        assert token.is_cancelled()
        raise native.PipelineCancelledError("shutdown cancelled active run")

    def blocked_reconnect() -> None:
        loop.call_soon_threadsafe(reconnecting.set)
        assert release_reconnect.wait(_TIMEOUT)
        connect()

    monkeypatch.setattr(
        native, "IndexingPipeline", lambda config: SimpleNamespace(run=blocked_native_run)
    )
    monkeypatch.setattr(provider, "connect", blocked_reconnect)
    monkeypatch.setattr(service, "rust_consumer_owns_database", observe_drain_ownership)
    monkeypatch.setattr(work_lock, "_lock", None)
    monkeypatch.setattr(work_lock, "_holders", 0)
    monkeypatch.setattr(work_lock, "_closed", False)
    work_lock.configure(tmp_path / "work.lock")
    monkeypatch.setattr(service, "_RUST_CONSUMER_STOP_TIMEOUT_SECONDS", 0.02)
    consumer = realtime_rust.RustRealtimeConsumer(
        services=service.services,
        config=service.config,
        project_root=root,
        max_files=1,
    )
    service.rust_consumer = consumer
    consumer.start()
    drain = None
    try:
        assert consumer.submit_event("modified", target) == (True, None)
        await asyncio.wait_for(entered.wait(), _TIMEOUT)
        assert consumer.submit_event("modified", late) == (True, None)

        daemon._quiesce_database_work()
        consumer.request_stop()
        drain = asyncio.create_task(daemon._drain_database_work())

        # Observe the real stop request rather than guessing when a thread ran.
        assert await asyncio.wait_for(asyncio.to_thread(consumer._stopping), _TIMEOUT)
        assert not native_unwound.is_set() and not drain.done()
        await asyncio.wait_for(service._stop_rust_consumer(), _TIMEOUT)
        assert tokens[0].is_cancelled()
        assert not consumer.stop_finished and not drain.done()

        release_native.set()
        await asyncio.wait_for(reconnecting.wait(), _TIMEOUT)
        await asyncio.wait_for(drain_checked_reconnect.wait(), _TIMEOUT)
        assert native_unwound.is_set()
        assert not provider.is_rust_pipeline_in_progress()
        assert not drain.done()

        release_reconnect.set()
        await asyncio.wait_for(asyncio.shield(drain), _TIMEOUT)
    finally:
        release_native.set()
        release_reconnect.set()
        assert await asyncio.wait_for(asyncio.to_thread(consumer.stop, _TIMEOUT), _TIMEOUT)
        if drain is not None and not drain.done():
            await asyncio.wait_for(drain, _TIMEOUT)

    status = consumer.status()
    assert consumer.stop_finished
    assert provider.is_connected
    assert status["last_batch_outcome"] == "cancelled"
    assert status["batches_run"] == 1
    assert status["failed_paths"] == []
    with pytest.raises(DatabaseTemporarilyUnavailableError), work_lock.hold():
        pytest.fail("The daemon admitted work after draining")


def _attach_consumer(
    service: RealtimeIndexingService, root: Path, **options: Any
) -> realtime_rust.RustRealtimeConsumer:
    """Start the native worker with the daemon's provider and no event producer."""
    consumer = realtime_rust.RustRealtimeConsumer(
        services=service.services,
        config=service.config,
        project_root=root,
        max_files=1,
        **options,
    )
    service.rust_consumer = consumer
    consumer.start()
    return consumer


async def test_shutdown_closes_database_without_waiting_for_folder_walk(
    daemon_env, monkeypatch
):
    root, daemon, service, provider = daemon_env
    folder = root / "remote"
    folder.mkdir()
    loop = asyncio.get_running_loop()
    walking = asyncio.Event()
    finish_walk = threading.Event()
    reads: list[str] = []
    list_paths = provider.list_file_paths_under_directory

    def blocked_walk(directory: Path) -> DiscoveryResult:
        loop.call_soon_threadsafe(walking.set)
        assert finish_walk.wait(_TIMEOUT)
        return DiscoveryResult([directory / "new.py"])

    def record_read(prefix: str) -> list[str]:
        reads.append(prefix)
        return list_paths(prefix)

    monkeypatch.setattr(provider, "list_file_paths_under_directory", record_read)
    monkeypatch.setattr(service, "_RUST_CONSUMER_STOP_TIMEOUT_SECONDS", 0.02)
    consumer = _attach_consumer(service, root, folder_discovery=blocked_walk)
    try:
        assert consumer.submit_event("dir_created", folder) == (True, None)
        await asyncio.wait_for(walking.wait(), _TIMEOUT)

        await asyncio.wait_for(daemon._graceful_shutdown(), _TIMEOUT / 2)

        assert not provider.is_connected
        assert not consumer.stop_finished
    finally:
        finish_walk.set()
        assert await asyncio.wait_for(asyncio.to_thread(consumer.stop, _TIMEOUT), _TIMEOUT)
    assert reads == []
    assert consumer.status()["failed_paths"] == []


async def test_drain_waits_for_folder_database_read(daemon_env, monkeypatch):
    root, daemon, service, provider = daemon_env
    folder = root / "sub"
    folder.mkdir()
    loop = asyncio.get_running_loop()
    reading = asyncio.Event()
    finish_read = threading.Event()
    list_paths = provider.list_file_paths_under_directory

    def blocked_read(prefix: str) -> list[str]:
        loop.call_soon_threadsafe(reading.set)
        assert finish_read.wait(_TIMEOUT)
        return list_paths(prefix)

    monkeypatch.setattr(provider, "list_file_paths_under_directory", blocked_read)
    consumer = _attach_consumer(
        service, root, folder_discovery=lambda directory: DiscoveryResult([])
    )
    drain = None
    try:
        assert consumer.submit_event("dir_created", folder) == (True, None)
        await asyncio.wait_for(reading.wait(), _TIMEOUT)
        assert not provider.is_rust_pipeline_in_progress()

        drain = asyncio.create_task(daemon._drain_database_work())
        loop_tick = asyncio.Event()
        loop.call_soon(loop_tick.set)
        await asyncio.wait_for(loop_tick.wait(), _TIMEOUT)

        assert not drain.done()
    finally:
        finish_read.set()
        if drain is not None:
            await asyncio.wait_for(drain, _TIMEOUT)
        assert await asyncio.wait_for(asyncio.to_thread(consumer.stop, _TIMEOUT), _TIMEOUT)
    assert consumer.status()["failed_paths"] == []


async def test_quiesce_wins_race_with_realtime_admission(daemon_env, monkeypatch):
    root, daemon, service, provider = daemon_env
    loop = asyncio.get_running_loop()
    loop_thread = threading.current_thread()
    checking_compaction = asyncio.Event()
    finish_probe = threading.Event()
    released_exclusion = threading.Event()
    check_compaction = provider.is_compaction_in_progress
    exclusion = rust_handover._exclusion_for(provider)
    release = exclusion.release

    def gated_compaction_probe() -> bool:
        if threading.current_thread() is not loop_thread:
            loop.call_soon_threadsafe(checking_compaction.set)
            assert finish_probe.wait(_TIMEOUT)
        return check_compaction()

    def record_exclusion_release(*args: Any) -> None:
        released_exclusion.set()
        release(*args)

    monkeypatch.setattr(provider, "is_compaction_in_progress", gated_compaction_probe)
    monkeypatch.setattr(exclusion, "release", record_exclusion_release)
    consumer = _attach_consumer(service, root)
    try:
        assert consumer.submit_event("deleted", root / "gone.py") == (True, None)
        await asyncio.wait_for(checking_compaction.wait(), _TIMEOUT)

        await asyncio.wait_for(daemon._drain_database_work(), _TIMEOUT / 2)

        assert not consumer.stop_finished
    finally:
        finish_probe.set()
        assert await asyncio.wait_for(asyncio.to_thread(consumer.stop, _TIMEOUT), _TIMEOUT)
    assert not released_exclusion.is_set()
    status = consumer.status()
    assert status["last_batch_outcome"] == "cancelled"
    assert status["failed_paths"] == []


async def test_drain_before_first_batch_does_not_wait_for_native_stop(
    daemon_env, monkeypatch
):
    root, daemon, service, _provider = daemon_env
    consumer = _attach_consumer(service, root)
    loop = asyncio.get_running_loop()
    entered_stop = asyncio.Event()
    finish_stop = threading.Event()
    stop_native = consumer._stop_native

    def blocked_stop(native: Any) -> None:
        loop.call_soon_threadsafe(entered_stop.set)
        assert finish_stop.wait(_TIMEOUT)
        stop_native(native)

    monkeypatch.setattr(consumer, "_stop_native", blocked_stop)
    try:
        await asyncio.wait_for(daemon._drain_database_work(), _TIMEOUT / 2)

        await asyncio.wait_for(entered_stop.wait(), _TIMEOUT)
        assert not consumer.stop_finished
        assert consumer.submit_event("deleted", root / "gone.py") == (False, "stopped")
        assert consumer.status()["batches_run"] == 0
    finally:
        finish_stop.set()
        assert await asyncio.wait_for(asyncio.to_thread(consumer.stop, _TIMEOUT), _TIMEOUT)


async def test_batch_waiting_for_bulk_cancels_before_bulk_releases(
    daemon_env, monkeypatch
):
    root, daemon, service, provider = daemon_env
    loop = asyncio.get_running_loop()
    waiting = asyncio.Event()
    condition = rust_handover._exclusion_for(provider).changed
    original_wait = condition.wait

    def observe_admission_wait(timeout: float | None = None) -> bool:
        loop.call_soon_threadsafe(waiting.set)
        return original_wait(timeout)

    monkeypatch.setattr(condition, "wait", observe_admission_wait)
    consumer = _attach_consumer(service, root)
    try:
        async with rust_handover.rust_bulk_database_handover(provider):
            assert consumer.submit_event("deleted", root / "gone.py") == (True, None)
            await asyncio.wait_for(waiting.wait(), _TIMEOUT)

            daemon._quiesce_database_work()
            assert await asyncio.wait_for(
                asyncio.to_thread(consumer.stop, _TIMEOUT / 2), _TIMEOUT
            )

            assert provider.is_rust_pipeline_in_progress()
            status = consumer.status()
            assert status["last_batch_outcome"] == "cancelled"
            assert status["failed_paths"] == []
    finally:
        assert await asyncio.wait_for(asyncio.to_thread(consumer.stop, _TIMEOUT), _TIMEOUT)


async def test_refused_stop_thread_cancels_scans_and_denies_waiting_batch_until_retry(
    daemon_env, monkeypatch
):
    root, daemon, service, provider = daemon_env
    loop = asyncio.get_running_loop()
    waiting_for_database = asyncio.Event()
    waiting_for_stop = asyncio.Event()
    scan_started = asyncio.Event()
    scan_cancelled = asyncio.Event()
    allow_stop_thread = threading.Event()
    attempts: list[str] = []
    warnings: list[str] = []
    consumer = _attach_consumer(service, root)
    condition = rust_handover._exclusion_for(provider).changed
    original_wait = condition.wait
    original_start = threading.Thread.start
    wait_for_stop_thread = consumer._stop_started.wait

    def fail_stop_start(thread: threading.Thread) -> None:
        if thread.name == "rust-consumer-stop":
            attempts.append(thread.name)
            if not allow_stop_thread.is_set():
                raise RuntimeError("no room for stop thread")
        original_start(thread)

    def observe_admission_wait(timeout: float | None = None) -> bool:
        loop.call_soon_threadsafe(waiting_for_database.set)
        return original_wait(timeout)

    def observe_stop_wait(timeout: float | None = None) -> bool:
        loop.call_soon_threadsafe(waiting_for_stop.set)
        assert wait_for_stop_thread(_TIMEOUT)
        return True

    async def scan() -> None:
        scan_started.set()
        try:
            await asyncio.wait_for(asyncio.Event().wait(), _TIMEOUT)
        finally:
            scan_cancelled.set()

    monkeypatch.setattr(threading.Thread, "start", fail_stop_start)
    monkeypatch.setattr(condition, "wait", observe_admission_wait)
    monkeypatch.setattr(consumer._stop_started, "wait", observe_stop_wait)
    sink = logger.add(warnings.append, level="WARNING", format="{message}")
    scan_task = asyncio.create_task(scan())
    daemon._scan_task = scan_task
    try:
        await asyncio.wait_for(scan_started.wait(), _TIMEOUT)
        async with rust_handover.rust_bulk_database_handover(provider):
            assert consumer.submit_event("deleted", root / "gone.py") == (True, None)
            await asyncio.wait_for(waiting_for_database.wait(), _TIMEOUT)

            daemon._quiesce_database_work()

            await asyncio.wait_for(scan_cancelled.wait(), _TIMEOUT)
            assert scan_task.cancelled()
            assert consumer.submit_event("deleted", root / "late.py") == (False, "stopped")
            assert service.start_rust_consumer() is None

        await asyncio.wait_for(waiting_for_stop.wait(), _TIMEOUT)
        await asyncio.wait_for(daemon._graceful_shutdown(), _TIMEOUT / 2)
        assert not provider.is_connected
        assert consumer.status()["last_batch_outcome"] is None
        assert any("no room for stop thread" in warning for warning in warnings)
    finally:
        scan_task.cancel()
        allow_stop_thread.set()
        attempts_before_retry = len(attempts)
        consumer.request_stop()
        logger.remove(sink)
        assert await asyncio.wait_for(asyncio.to_thread(consumer.stop, _TIMEOUT), _TIMEOUT)
    assert len(attempts) == attempts_before_retry + 1
    status = consumer.status()
    assert status["last_batch_outcome"] == "cancelled"
    assert status["failed_paths"] == []
