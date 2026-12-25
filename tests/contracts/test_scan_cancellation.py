"""Exercise cancellation across the native scan and database ownership boundary."""

import argparse
import asyncio
import selectors
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Coroutine
from contextvars import Context
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from chunkhound import pipeline_bridge
from chunkhound.providers.database.duckdb_provider import DuckDBProvider
from chunkhound.services.rust_pipeline_runner import (
    RustPhaseResult,
    run_rust_indexing_phase,
)
from tests.contracts.pipeline_harness import (
    collect_chunk_tuples_from_duckdb,
    files_table_paths,
)
from tests.contracts.test_pipeline_cancellation import parse_fixture

_TIMEOUT = 30
_SIGNAL_CALLBACK_TIMEOUT = 3 * _TIMEOUT
_DELIVERY_TEST_TIMEOUT = 15


def _project(root: Path, count: int) -> list[tuple[Path, str | None]]:
    """Create a project with distinguishable files and chunks."""
    root.mkdir()
    files: list[tuple[Path, str | None]] = []
    for i in range(count):
        path = root / f"file_{i:03}.py"
        path.write_text(f"def marker_{i}():\n    return {i}\n", encoding="utf-8")
        files.append((path, None))
    return files


def _scan(
    db: DuckDBProvider, root: Path, files: list[tuple[Path, str | None]]
) -> Coroutine[Any, Any, RustPhaseResult]:
    """Run an incremental scan through the production ownership handoff."""
    return run_rust_indexing_phase(
        db=db,
        project_root=root,
        files_to_process=files,
        cleanup_scope=None,
        force_reindex=False,
        do_cleanup=True,
        config=None,
        embedding_provider=None,
        progress=None,
        diff_task=None,
        parse_task=None,
    )


def _watch_ownership(
    patch: pytest.MonkeyPatch,
    db: DuckDBProvider,
    *,
    on_native_return: Callable[[], None] | None = None,
) -> threading.Event:
    """Guard resource release and optionally observe native exit on the worker."""
    # Another test in this process can replace the module.
    import chunkhound_native as native

    finished = threading.Event()
    constructor = native.IndexingPipeline
    connect = db.connect
    to_thread = asyncio.to_thread

    def tracked_pipeline(config: dict[str, Any]) -> SimpleNamespace:
        """Observe the return or exception from the actual native call."""
        pipeline = constructor(config)

        def run(**kwargs: Any) -> Any:
            """Record native exit regardless of its outcome."""
            try:
                return pipeline.run(**kwargs)
            finally:
                finished.set()
                if on_native_return is not None:
                    on_native_return()

        return SimpleNamespace(run=run)

    def reconnect() -> None:
        """Reject overlapping writers before touching the database."""
        assert finished.is_set(), "Python tried to reconnect before Rust returned"
        connect()

    async def checked_to_thread(
        func: Callable[..., Any], /, *args: Any, **kwargs: Any
    ) -> Any:
        """Check cleanup ordering at submission, not executor scheduling time."""
        if func is pipeline_bridge._shutdown_embed_thread_resources:
            assert finished.is_set(), "Embedding cleanup started before Rust returned"
        return await to_thread(func, *args, **kwargs)

    patch.setattr(native, "IndexingPipeline", tracked_pipeline)
    patch.setattr(db, "connect", reconnect)
    patch.setattr(asyncio, "to_thread", checked_to_thread)
    return finished


async def test_cancelled_scan_drains_and_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "project"
    files = _project(root, 401)
    resumed = tmp_path / "resumed"
    fresh = tmp_path / "fresh"
    db = DuckDBProvider(resumed / "chunks.db", base_directory=root)
    loop = asyncio.get_running_loop()
    blocked = asyncio.Event()
    writing = asyncio.Event()
    release = threading.Event()
    batches: list[int] = []
    note_progress = db.note_rust_pipeline_progress

    def progress(phase: str, current: int = 0, total: int = 0, chunks: int = 0) -> None:
        """Signal when a batch has reached the writer for partial-index recovery."""
        note_progress(phase, current, total, chunks)
        if phase == "write-data":
            loop.call_soon_threadsafe(writing.set)

    def parse(paths: list[str], config: Any, **kwargs: Any) -> list:
        """Hold an in-flight batch while the scan receives both cancellations."""
        batches.append(len(paths))
        if len(batches) == 2:
            loop.call_soon_threadsafe(blocked.set)
            assert release.wait(_TIMEOUT), "Timed out holding native parse callback"
        return parse_fixture(paths, config)

    monkeypatch.setattr(pipeline_bridge, "parse_batch_callback", parse)
    db.connect()
    try:
        with monkeypatch.context() as patch:
            finished = _watch_ownership(patch, db)
            patch.setattr(db, "note_rust_pipeline_progress", progress)
            scan = asyncio.create_task(_scan(db, root, files))
            try:
                await asyncio.wait_for(blocked.wait(), timeout=_TIMEOUT)
                await asyncio.wait_for(writing.wait(), timeout=_TIMEOUT)
                for reason in ("stop scan", "stop again"):
                    assert scan.cancel(reason)
                    await asyncio.sleep(0)
                    assert not scan.done()
                    assert not db.is_connected
            finally:
                release.set()
                done, _ = await asyncio.wait({scan}, timeout=_TIMEOUT)
                if blocked.is_set():
                    assert await asyncio.to_thread(finished.wait, _TIMEOUT)
                assert scan in done, "Cancelled scan did not finish"
            with pytest.raises(asyncio.CancelledError):
                scan.result()
            assert db.is_connected
            assert 0 < sum(batches) < len(files), "Cancellation did not skip batches"
            assert 0 < db.get_stats()["files"] < len(files)

        await _scan(db, root, files)
    finally:
        db.close()

    fresh_db = DuckDBProvider(fresh / "chunks.db", base_directory=root)
    try:
        fresh_db.connect()
        await _scan(fresh_db, root, files)
    finally:
        fresh_db.close()

    assert (
        files_table_paths(resumed)
        == files_table_paths(fresh)
        == {path.name for path, _ in files}
    )
    chunks = collect_chunk_tuples_from_duckdb(resumed)
    assert len(chunks) == len(files)
    assert chunks == collect_chunk_tuples_from_duckdb(fresh)


def _wait_for_marker(
    path: Path,
    *,
    process: subprocess.Popen[bytes] | None = None,
    timeout: float = _TIMEOUT,
) -> None:
    """Wait for a cross-process rendezvous without an unbounded read."""
    deadline = time.monotonic() + timeout
    while not path.exists():
        if process is not None and process.poll() is not None:
            raise AssertionError(f"Scan process exited before {path.name}")
        if time.monotonic() >= deadline:
            raise AssertionError(f"Timed out waiting for {path.name}")
        time.sleep(0.01)


def _run_signal_child(directory: Path, *, interrupt_delivery: bool) -> None:
    """Run a scan under the default interrupt handling with a file-gated callback."""
    root = directory / "project"
    files = _project(root, 1)
    db = DuckDBProvider(directory / "chunks.db", base_directory=root)
    scan_task: asyncio.Task | None = None
    native_worker: threading.Thread | None = None
    delivery_interrupted = False

    def record_native_worker() -> None:
        """Identify the thread that will post the finished native result."""
        nonlocal native_worker
        native_worker = threading.current_thread()

    class InterruptDeliveryLoop(asyncio.SelectorEventLoop):
        """Deliver a signal in the callback that hands off the worker's result."""

        def call_soon_threadsafe(
            self,
            callback: Callable[..., Any],
            *args: Any,
            context: Context | None = None,
        ) -> asyncio.Handle:
            """Interrupt the first callback posted by the finished native worker."""
            if delivery_interrupted or threading.current_thread() is not native_worker:
                return super().call_soon_threadsafe(callback, *args, context=context)

            def deliver() -> None:
                """Raise the signal before the result can reach the event loop."""
                nonlocal delivery_interrupted
                if not delivery_interrupted:
                    delivery_interrupted = True
                    (directory / "delivery-interrupted").touch()
                    signal.raise_signal(signal.SIGINT)
                callback(*args)

            return super().call_soon_threadsafe(deliver, context=context)

    loop_type = (
        InterruptDeliveryLoop if interrupt_delivery else asyncio.SelectorEventLoop
    )

    class IdleSelector(selectors.DefaultSelector):
        """Acknowledge each cancellation after runnable callbacks have drained."""

        def select(
            self, timeout: float | None = None
        ) -> list[tuple[selectors.SelectorKey, int]]:
            """Signal that the scan is still waiting after cancellation delivery."""
            if (
                timeout != 0
                and scan_task is not None
                and not scan_task.done()
                and (count := scan_task.cancelling())
            ):
                (directory / f"idle-after-cancel-{count}").touch()
            return super().select(timeout)

    def parse(paths: list[str], config: Any, **kwargs: Any) -> list:
        """Keep the real native scan pending until the parent releases it."""
        (directory / "parse-blocked").touch()
        _wait_for_marker(directory / "release-parse", timeout=_SIGNAL_CALLBACK_TIMEOUT)
        return parse_fixture(paths, config)

    async def scan() -> None:
        """Make the scan itself the task that receives the interrupts."""
        nonlocal scan_task
        scan_task = asyncio.current_task()
        await _scan(db, root, files)

    db.connect()
    try:
        with pytest.MonkeyPatch.context() as patch:
            _watch_ownership(patch, db, on_native_return=record_native_worker)
            patch.setattr(pipeline_bridge, "parse_batch_callback", parse)
            try:
                asyncio.run(scan(), loop_factory=lambda: loop_type(IdleSelector()))
            except KeyboardInterrupt:
                assert not interrupt_delivery or delivery_interrupted
                assert scan_task is not None and scan_task.cancelled()
                assert db.is_connected, "The interrupted scan did not reconnect"
            else:
                raise AssertionError("Expected KeyboardInterrupt from asyncio.run")
    finally:
        db.close()


def _exercise_double_ctrl_c(directory: Path, *, interrupt_delivery: bool) -> None:
    """Coordinate the signal child and reap it even if shutdown stalls."""
    command = [sys.executable, "-m", __name__, str(directory)]
    deadline = None
    if interrupt_delivery:
        command.append("--interrupt-delivery")
        deadline = time.monotonic() + _DELIVERY_TEST_TIMEOUT

    def remaining_time() -> float:
        """Bound the delivery reproduction across all rendezvous points."""
        if deadline is None:
            return _TIMEOUT
        return max(0.0, deadline - time.monotonic())

    log_path = directory / "child.log"
    with log_path.open("w", encoding="utf-8") as log:
        process = subprocess.Popen(
            command,
            cwd=Path(__file__).resolve().parents[2],
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            _wait_for_marker(
                directory / "parse-blocked", process=process, timeout=remaining_time()
            )
            process.send_signal(signal.SIGINT)
            _wait_for_marker(
                directory / "idle-after-cancel-1",
                process=process,
                timeout=remaining_time(),
            )
            if not interrupt_delivery:
                process.send_signal(signal.SIGINT)
                _wait_for_marker(directory / "idle-after-cancel-2", process=process)
            (directory / "release-parse").touch()
            if interrupt_delivery:
                _wait_for_marker(
                    directory / "delivery-interrupted",
                    process=process,
                    timeout=remaining_time(),
                )
            assert process.wait(timeout=remaining_time()) == 0
        except (AssertionError, subprocess.TimeoutExpired) as exc:
            raise AssertionError(log_path.read_text(encoding="utf-8")) from exc
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=_TIMEOUT)


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX SIGINT delivery")
def test_double_ctrl_c_drains_before_reconnect(tmp_path: Path) -> None:
    _exercise_double_ctrl_c(tmp_path, interrupt_delivery=False)


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX SIGINT delivery")
def test_ctrl_c_during_native_result_delivery_reconnects(tmp_path: Path) -> None:
    _exercise_double_ctrl_c(tmp_path, interrupt_delivery=True)


def main() -> None:
    """Entry point for the interrupt-test subprocess."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--interrupt-delivery", action="store_true")
    args = parser.parse_args()
    _run_signal_child(args.directory, interrupt_delivery=args.interrupt_delivery)


if __name__ == "__main__":
    main()
