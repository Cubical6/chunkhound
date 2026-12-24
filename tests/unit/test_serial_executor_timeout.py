"""Exercise timeout behavior while the serial database worker is occupied."""

import asyncio
import threading
from collections.abc import Iterator
from typing import Any

import pytest

from chunkhound.providers.database import serial_executor
from chunkhound.providers.database.serial_executor import (
    DatabaseOperationTimeoutError,
    SerialDatabaseExecutor,
)


class _Provider:
    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.calls: list[str] = []

    def _create_connection(self) -> object:
        return self

    def close(self) -> None:
        """Record when the worker's connection is closed."""
        self.calls.append("close")

    def _executor_block(self, conn: object, state: object) -> None:
        """Hold the worker until the caller has observed the timeout."""
        self.calls.append("block_started")
        self.started.set()
        self.release.wait()
        self.calls.append("block_finished")

    def _executor_barrier(self, conn: object, state: object) -> None:
        self.calls.append("barrier")

    def _executor_search_semantic(self, conn: object, state: object) -> None:
        self.calls.append("search_semantic")

    def _executor_insert_file(self, conn: object, state: object) -> None:
        self.calls.append("insert_file")

    def _executor_connect(self, conn: object, state: object) -> None:
        self.calls.append("connect")

    def _executor_disconnect(self, conn: object, state: object) -> None:
        self.calls.append("disconnect")

    def _executor_commit_transaction(self, conn: object, state: object) -> None:
        self.calls.append("commit_transaction")

    def _executor_rollback_transaction(self, conn: object, state: object) -> None:
        self.calls.append("rollback_transaction")

    def _executor_insert_embeddings_batch(self, conn: object, state: object) -> None:
        self.calls.append("insert_embeddings_batch")

    def _executor_raise_timeout(
        self, conn: object, state: object, error: TimeoutError
    ) -> None:
        raise error


@pytest.fixture
def database() -> Iterator[tuple[SerialDatabaseExecutor, _Provider]]:
    """Release the worker before closing the executor, even after a failure."""
    executor = SerialDatabaseExecutor()
    provider = _Provider()
    try:
        yield executor, provider
    finally:
        provider.release.set()
        executor.shutdown()


@pytest.fixture
def blocked_wait(
    database: tuple[SerialDatabaseExecutor, _Provider], monkeypatch: pytest.MonkeyPatch
) -> TimeoutError:
    """Expire waits only after the worker is known to be occupied."""
    executor, provider = database
    resolve_timeout = executor.resolve_timeout

    def expire_while_blocked(operation_name: str) -> float:
        """Keep the drain wait bounded without racing the worker's startup."""
        if operation_name == "block":
            assert provider.started.wait(resolve_timeout(operation_name))
        if operation_name == "barrier":
            return resolve_timeout(operation_name)
        return 0.0

    monkeypatch.setattr(executor, "resolve_timeout", expire_while_blocked)
    with pytest.raises(TimeoutError) as timeout:
        executor.execute_sync(provider, "block")
    return timeout.value


@pytest.mark.parametrize("operation", ["search_semantic", "insert_file"])
def test_expired_queued_operation_will_not_run(
    database: tuple[SerialDatabaseExecutor, _Provider],
    blocked_wait: TimeoutError,
    operation: str,
) -> None:
    executor, provider = database
    with pytest.raises(DatabaseOperationTimeoutError) as timeout:
        executor.execute_sync(provider, operation)

    provider.release.set()
    executor.execute_sync(provider, "barrier")

    assert provider.calls == ["block_started", "block_finished", "barrier"]
    assert timeout.value.may_still_complete is False
    assert str(timeout.value).startswith(f"Operation '{operation}' timed out")
    assert "never started and will not run" in str(timeout.value)


def test_running_operation_finishes_after_timeout(
    database: tuple[SerialDatabaseExecutor, _Provider], blocked_wait: TimeoutError
) -> None:
    executor, provider = database
    assert provider.calls == ["block_started"]
    assert isinstance(blocked_wait, DatabaseOperationTimeoutError)
    assert blocked_wait.may_still_complete is True
    assert "may still complete" in str(blocked_wait)

    provider.release.set()
    executor.execute_sync(provider, "barrier")

    assert provider.calls == ["block_started", "block_finished", "barrier"]


@pytest.mark.parametrize(
    "operation",
    [
        "connect",
        "disconnect",
        "commit_transaction",
        "rollback_transaction",
        "insert_embeddings_batch",
    ],
)
def test_required_operation_still_runs_in_order_after_queued_timeout(
    database: tuple[SerialDatabaseExecutor, _Provider],
    blocked_wait: TimeoutError,
    operation: str,
) -> None:
    executor, provider = database
    with pytest.raises(DatabaseOperationTimeoutError) as timeout:
        executor.execute_sync(provider, operation)

    provider.release.set()
    executor.execute_sync(provider, "barrier")

    assert provider.calls == ["block_started", "block_finished", operation, "barrier"]
    assert timeout.value.may_still_complete is True


def test_provider_timeout_passes_through_unchanged(
    database: tuple[SerialDatabaseExecutor, _Provider],
) -> None:
    executor, provider = database
    error = TimeoutError("provider")
    with pytest.raises(TimeoutError) as raised:
        executor.execute_sync(provider, "raise_timeout", error)
    assert raised.value is error


def test_expired_activity_probe_will_not_run(
    database: tuple[SerialDatabaseExecutor, _Provider],
    blocked_wait: TimeoutError,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executor, provider = database
    get_state = serial_executor.get_thread_local_state

    def record_state_access() -> dict[str, Any]:
        provider.calls.append("state_access")
        return get_state()

    monkeypatch.setattr(serial_executor, "get_thread_local_state", record_state_access)
    assert executor.get_last_activity_time() is None

    provider.release.set()
    executor.execute_sync(provider, "barrier")

    assert provider.calls == [
        "block_started",
        "block_finished",
        "state_access",
        "barrier",
    ]


async def test_expired_async_wait_does_not_run_queued_operation(
    database: tuple[SerialDatabaseExecutor, _Provider], blocked_wait: TimeoutError
) -> None:
    executor, provider = database
    dispatched = asyncio.Event()
    operation = asyncio.create_task(executor.execute_async(provider, "search_semantic"))
    # The task reaches its executor await before this later ready callback runs.
    asyncio.get_running_loop().call_soon(dispatched.set)
    await dispatched.wait()

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(operation, timeout=0)

    provider.release.set()
    await executor.execute_async(provider, "barrier")

    assert provider.calls == ["block_started", "block_finished", "barrier"]
