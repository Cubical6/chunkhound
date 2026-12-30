"""Exercise ownership refusal and recovery at the shared database boundary."""

import asyncio
import threading
import weakref
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest
from loguru import logger

from chunkhound.providers.database.serial_executor import (
    DatabaseCompactionInProgressError,
    DatabaseTemporarilyUnavailableError,
)
from chunkhound.services import rust_handover, rust_pipeline_runner
from chunkhound.services.rust_handover import (
    rust_bulk_database_handover,
    rust_database_handover,
)
from chunkhound.utils import work_lock


@pytest.fixture
def configured_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Use a real daemon lock without changing admission for other tests."""
    monkeypatch.setattr(work_lock, "_lock", None)
    monkeypatch.setattr(work_lock, "_holders", 0)
    monkeypatch.setattr(work_lock, "_closed", False)
    path = tmp_path / "work.lock"
    work_lock.configure(path)
    return path


class _Provider:
    """Record connection changes and allow each database operation to fail."""

    db_path = Path("index.duckdb")

    def __init__(self) -> None:
        self.compacting = False
        self.flag = False
        self.calls: list[str] = []
        self.release_error: Exception | None = None
        self.connect_error: Exception | None = None

    def set_rust_pipeline_in_progress(self, active: bool) -> None:
        self.calls.append("set flag" if active else "clear flag")
        self.flag = active

    def is_compaction_in_progress(self) -> bool:
        self.calls.append("check compaction")
        return self.compacting

    def release_for_rust_pipeline(self) -> None:
        self.calls.append("release")
        if self.release_error is not None:
            raise self.release_error

    def connect(self) -> None:
        self.calls.append("connect")
        if self.connect_error is not None:
            raise self.connect_error


def test_compaction_refusal_clears_flag_without_releasing_or_connecting() -> None:
    provider = _Provider()
    provider.compacting = True

    with pytest.raises(DatabaseCompactionInProgressError):
        with rust_database_handover(provider):
            pytest.fail("Entered native work during compaction")

    assert provider.calls == ["set flag", "check compaction", "clear flag"]
    assert provider.flag is False


def test_handover_requires_provider_compaction_check() -> None:
    observed = _Provider()
    class ProviderWithoutCompactionCheck:
        pass

    provider = ProviderWithoutCompactionCheck()
    provider.set_rust_pipeline_in_progress = observed.set_rust_pipeline_in_progress
    provider.release_for_rust_pipeline = observed.release_for_rust_pipeline
    provider.connect = observed.connect

    with pytest.raises(AttributeError) as raised:
        with rust_database_handover(provider):
            pytest.fail("Entered native work without a compaction check")

    assert raised.value.name == "is_compaction_in_progress"
    assert observed.calls == ["set flag", "clear flag"]


def test_failed_release_reconnects_once_and_leaves_lock_free(
    configured_lock: Path,
) -> None:
    provider = _Provider()
    release_error = RuntimeError("could not release both connections")
    provider.release_error = release_error

    with pytest.raises(RuntimeError) as raised:
        with rust_database_handover(provider):
            pytest.fail("Entered native work after release failed")

    assert raised.value is release_error
    assert provider.calls == [
        "set flag",
        "check compaction",
        "release",
        "clear flag",
        "connect",
    ]
    assert provider.flag is False
    with work_lock.exclusive(configured_lock):
        pass


def test_body_error_clears_flag_and_releases_lock_before_reconnect(
    configured_lock: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = _Provider()
    body_error = ValueError("native run failed")
    connect = provider.connect

    def check_reconnect() -> None:
        """Require both ownership guards to be clear at reconnection."""
        assert provider.flag is False
        with work_lock.exclusive(configured_lock):
            connect()

    monkeypatch.setattr(provider, "connect", check_reconnect)

    with pytest.raises(ValueError) as raised:
        with rust_database_handover(provider):
            raise body_error

    assert raised.value is body_error
    assert provider.calls == [
        "set flag",
        "check compaction",
        "release",
        "clear flag",
        "connect",
    ]


@pytest.mark.parametrize("kind", ["asyncio", "native"])
def test_reconnect_failure_does_not_replace_cancellation(kind: str) -> None:
    if kind == "asyncio":
        cancellation: BaseException = asyncio.CancelledError("scan stopped")
    else:
        from chunkhound_native import PipelineCancelledError

        cancellation = PipelineCancelledError("batch stopped")
    provider = _Provider()
    provider.connect_error = RuntimeError("reopen failed")
    warnings: list[str] = []
    sink = logger.add(warnings.append, level="WARNING", format="{message}")

    try:
        with pytest.raises(type(cancellation)) as raised:
            with rust_database_handover(provider):
                raise cancellation
    finally:
        logger.remove(sink)

    assert raised.value is cancellation
    assert any(
        "reconnect failed after cancellation: reopen failed" in warning
        for warning in warnings
    )
    assert provider.calls[-2:] == ["clear flag", "connect"]


@pytest.mark.parametrize(
    "body_error", [None, RuntimeError("native run failed")], ids=["success", "error"]
)
def test_reconnect_failure_surfaces_outside_cancellation(
    body_error: RuntimeError | None,
) -> None:
    provider = _Provider()
    reconnect_error = RuntimeError("reopen failed")
    provider.connect_error = reconnect_error

    with pytest.raises(RuntimeError) as raised:
        with rust_database_handover(provider):
            if body_error is not None:
                raise body_error

    assert raised.value is reconnect_error


def test_handover_without_provider_still_protects_native_work(
    configured_lock: Path,
) -> None:
    with rust_database_handover(None):
        with pytest.raises(work_lock.WorkLockUnavailableError):
            with work_lock.exclusive(configured_lock):
                pytest.fail("Native work did not prevent daemon replacement")

    with work_lock.exclusive(configured_lock):
        pass


_TIMEOUT = 5.0


@pytest.fixture
def scan_polls(monkeypatch: pytest.MonkeyPatch) -> asyncio.Queue[asyncio.Event]:
    """Let the event loop observe and advance each bulk admission poll."""
    polls: asyncio.Queue[asyncio.Event] = asyncio.Queue()

    async def poll(_interval: float) -> None:
        resume = asyncio.Event()
        polls.put_nowait(resume)
        await asyncio.wait_for(resume.wait(), _TIMEOUT)

    monkeypatch.setattr(
        rust_handover,
        "asyncio",
        SimpleNamespace(sleep=poll, CancelledError=asyncio.CancelledError),
    )
    return polls


async def _bulk_scan(provider: _Provider, root: Path) -> None:
    """Run the bulk phase with embeddings and rendering disabled."""
    await rust_pipeline_runner.run_rust_indexing_phase(
        db=provider,
        config=None,
        embedding_provider=None,
        progress=None,
        files_to_process=[],
        project_root=root,
        cleanup_scope=None,
        force_reindex=False,
        do_cleanup=False,
        diff_task=None,
        parse_task=None,
    )


def _realtime_batch(
    provider: _Provider,
    run: Callable[[], None],
    stopping: Callable[[], bool] = lambda: False,
) -> bool:
    """Run the synchronous handover used on the realtime worker."""
    with rust_database_handover(provider, stopping) as admitted:
        if admitted:
            run()
    return admitted


async def test_bulk_scan_waits_through_batch_reconnect_without_blocking_loop(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    scan_polls: asyncio.Queue[asyncio.Event],
) -> None:
    provider = _Provider()
    loop = asyncio.get_running_loop()
    running = asyncio.Event()
    reconnecting = asyncio.Event()
    finish_native = threading.Event()
    finish_connect = threading.Event()
    steps: list[str] = []
    connect = provider.connect

    def run_batch() -> None:
        loop.call_soon_threadsafe(running.set)
        assert finish_native.wait(_TIMEOUT)
        steps.append("batch ended")

    def reconnect() -> None:
        if not reconnecting.is_set():
            loop.call_soon_threadsafe(reconnecting.set)
            assert finish_connect.wait(_TIMEOUT)
            steps.append("batch reconnected")
        connect()

    async def run_scan(*args, **kwargs) -> dict:
        steps.append("bulk began")
        return {}

    monkeypatch.setattr(provider, "connect", reconnect)
    monkeypatch.setattr(rust_pipeline_runner, "run_rust_pipeline", run_scan)
    batch = asyncio.create_task(asyncio.to_thread(_realtime_batch, provider, run_batch))
    scan = None
    try:
        await asyncio.wait_for(running.wait(), _TIMEOUT)
        expected = ["check compaction", "set flag", "check compaction", "release"]
        scan = asyncio.create_task(_bulk_scan(provider, tmp_path))
        poll = await asyncio.wait_for(scan_polls.get(), _TIMEOUT)
        assert provider.calls == expected
        assert provider.flag and not scan.done()

        finish_native.set()
        await asyncio.wait_for(reconnecting.wait(), _TIMEOUT)
        poll.set()
        poll = await asyncio.wait_for(scan_polls.get(), _TIMEOUT)
        assert provider.calls == [*expected, "clear flag"]
        assert steps == ["batch ended"]

        finish_connect.set()
        assert await asyncio.wait_for(batch, _TIMEOUT)
        poll.set()
        await asyncio.wait_for(scan, _TIMEOUT)
    finally:
        finish_native.set()
        finish_connect.set()
        if scan is not None and not scan.done():
            scan.cancel()
        await asyncio.wait_for(batch, _TIMEOUT)

    assert steps == ["batch ended", "batch reconnected", "bulk began"]
    assert provider.calls.count("release") == provider.calls.count("connect") == 2


async def test_cancelling_a_waiting_bulk_scan_admits_the_next_batch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    scan_polls: asyncio.Queue[asyncio.Event],
) -> None:
    provider = _Provider()
    owner_running = asyncio.Event()
    next_ran = asyncio.Event()
    release_owner = threading.Event()
    stop_next = threading.Event()
    loop = asyncio.get_running_loop()

    def run_owner() -> None:
        loop.call_soon_threadsafe(owner_running.set)
        assert release_owner.wait(_TIMEOUT)

    async def unexpected_scan(*args, **kwargs) -> dict:
        pytest.fail("A cancelled scan entered the pipeline")

    monkeypatch.setattr(rust_pipeline_runner, "run_rust_pipeline", unexpected_scan)
    owner = asyncio.create_task(asyncio.to_thread(_realtime_batch, provider, run_owner))
    try:
        await asyncio.wait_for(owner_running.wait(), _TIMEOUT)
        scan = asyncio.create_task(_bulk_scan(provider, tmp_path))
        try:
            await asyncio.wait_for(scan_polls.get(), _TIMEOUT)
        finally:
            scan.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(scan, _TIMEOUT)
    finally:
        release_owner.set()
        assert await asyncio.wait_for(owner, _TIMEOUT)

    next_batch = asyncio.create_task(
        asyncio.to_thread(
            _realtime_batch,
            provider,
            lambda: loop.call_soon_threadsafe(next_ran.set),
            stop_next.is_set,
        )
    )
    try:
        await asyncio.wait_for(next_ran.wait(), _TIMEOUT)
        assert await asyncio.wait_for(asyncio.shield(next_batch), _TIMEOUT)
    finally:
        stop_next.set()
        await asyncio.wait_for(next_batch, _TIMEOUT)


async def test_waiting_bulk_scan_precedes_next_realtime_batch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    scan_polls: asyncio.Queue[asyncio.Event],
) -> None:
    provider = _Provider()
    loop = asyncio.get_running_loop()
    owner_running = asyncio.Event()
    contender_checked = asyncio.Event()
    release_owner = threading.Event()
    stop_contender = threading.Event()
    order: list[str] = []
    exclusion = rust_handover._exclusion_for(provider)
    condition = exclusion.changed
    original_wait = condition.wait

    def wait_after_owner(timeout: float | None = None) -> bool:
        if release_owner.is_set() and not exclusion.held:
            loop.call_soon_threadsafe(contender_checked.set)
        return original_wait(timeout)

    def run_owner() -> None:
        loop.call_soon_threadsafe(owner_running.set)
        assert release_owner.wait(_TIMEOUT)

    def run_contender() -> None:
        order.append("realtime")
        loop.call_soon_threadsafe(contender_checked.set)

    async def run_scan(*args, **kwargs) -> dict:
        order.append("bulk")
        return {}

    monkeypatch.setattr(condition, "wait", wait_after_owner)
    monkeypatch.setattr(rust_pipeline_runner, "run_rust_pipeline", run_scan)
    owner = asyncio.create_task(asyncio.to_thread(_realtime_batch, provider, run_owner))
    scan = contender = None
    try:
        await asyncio.wait_for(owner_running.wait(), _TIMEOUT)
        scan = asyncio.create_task(_bulk_scan(provider, tmp_path))
        poll = await asyncio.wait_for(scan_polls.get(), _TIMEOUT)
        contender = asyncio.create_task(
            asyncio.to_thread(
                _realtime_batch, provider, run_contender, stop_contender.is_set
            )
        )
        release_owner.set()
        assert await asyncio.wait_for(owner, _TIMEOUT)
        await asyncio.wait_for(contender_checked.wait(), _TIMEOUT)
        assert not order
        poll.set()
        await asyncio.wait_for(scan, _TIMEOUT)
        assert await asyncio.wait_for(asyncio.shield(contender), _TIMEOUT)
    finally:
        release_owner.set()
        stop_contender.set()
        if scan is not None and not scan.done():
            scan.cancel()
        if contender is not None:
            await asyncio.wait_for(contender, _TIMEOUT)
        await asyncio.wait_for(owner, _TIMEOUT)

    assert order == ["bulk", "realtime"]


@pytest.mark.parametrize("route", ["bulk", "realtime"])
async def test_handover_checks_and_takes_in_one_critical_section(
    monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    provider = _Provider()
    exclusion = rust_handover._exclusion_for(provider)

    class AdmissionSections(threading.Condition):
        """Tag each acquisition so unlocking between check and take is visible."""

        active: object | None = None

        def __enter__(self) -> None:
            super().__enter__()
            self.active = object()

        def __exit__(self, *exc: object) -> None:
            self.active = None
            super().__exit__(*exc)

    sections = AdmissionSections()
    last_checked: object | None = None

    def read_held(state) -> bool:
        nonlocal last_checked
        last_checked = sections.active
        return state.__dict__["held"]

    def write_held(state, value: bool) -> None:
        if value:
            assert last_checked is not None and sections.active is last_checked
        state.__dict__["held"] = value

    monkeypatch.setattr(exclusion, "changed", sections)
    monkeypatch.setattr(
        type(exclusion), "held", property(read_held, write_held), raising=False
    )

    if route == "bulk":
        async with asyncio.timeout(_TIMEOUT), rust_bulk_database_handover(provider):
            assert provider.flag
    else:
        with rust_database_handover(provider, lambda: False) as admitted:
            assert admitted and provider.flag


@pytest.mark.parametrize(
    ("exit_path", "expected"),
    [
        ("release", RuntimeError),
        ("reconnect", RuntimeError),
        ("compaction", DatabaseCompactionInProgressError),
        ("closed", DatabaseTemporarilyUnavailableError),
        ("body", ValueError),
        ("cancel", asyncio.CancelledError),
    ],
)
async def test_bulk_handover_frees_exclusion_on_every_exit(
    configured_lock: Path,
    monkeypatch: pytest.MonkeyPatch,
    exit_path: str,
    expected: type[BaseException],
) -> None:
    provider = _Provider()
    if exit_path == "release":
        provider.release_error = RuntimeError("could not release")
    if exit_path == "reconnect":
        provider.connect_error = RuntimeError("could not reconnect")
    if exit_path == "compaction":
        provider.compacting = True
    if exit_path == "closed":
        assert work_lock.close_if_idle()

    with pytest.raises(expected):
        async with asyncio.timeout(_TIMEOUT), rust_bulk_database_handover(provider):
            if exit_path == "body":
                raise ValueError("native run failed")
            if exit_path == "cancel":
                raise asyncio.CancelledError

    provider.release_error = provider.connect_error = None
    provider.compacting = False
    monkeypatch.setattr(work_lock, "_closed", False)
    async with asyncio.timeout(_TIMEOUT), rust_bulk_database_handover(provider):
        assert provider.flag
    assert not provider.flag


async def test_exclusion_is_per_object_and_does_not_keep_providers_alive() -> None:
    class EqualProvider(_Provider):
        def __eq__(self, other: object) -> bool:
            return isinstance(other, EqualProvider)

        def __hash__(self) -> int:
            return 0

    first, second = EqualProvider(), EqualProvider()
    reference = weakref.ref(first)

    async with asyncio.timeout(_TIMEOUT), rust_bulk_database_handover(first):
        async with rust_bulk_database_handover(second):
            assert first.flag and second.flag

    del first
    assert reference() is None


async def test_uncontended_bulk_scan_never_polls(monkeypatch, tmp_path) -> None:
    provider = _Provider()

    async def unexpected_poll(_interval: float) -> None:
        pytest.fail("The only owner should never have to wait")

    async def run_scan(*args, **kwargs) -> dict:
        assert provider.flag
        return {}

    monkeypatch.setattr(
        rust_handover,
        "asyncio",
        SimpleNamespace(sleep=unexpected_poll, CancelledError=asyncio.CancelledError),
    )
    monkeypatch.setattr(rust_pipeline_runner, "run_rust_pipeline", run_scan)

    await asyncio.wait_for(_bulk_scan(provider, tmp_path), _TIMEOUT)

    assert provider.calls == [
        "set flag", "check compaction", "release", "clear flag", "connect"
    ]
