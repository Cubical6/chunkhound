"""Exercise daemon kill and shutdown admission against OS and DuckDB boundaries."""

import argparse
import asyncio
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import duckdb
import psutil
import pytest

from chunkhound.api.cli.commands import run as index_command
from chunkhound.core.config.config import Config
from chunkhound.core.exceptions import RustPipelineError
from chunkhound.daemon import discovery as discovery_module
from chunkhound.daemon import process as daemon_process
from chunkhound.daemon.discovery import (
    DaemonDiscovery,
    DaemonStartupHandle,
    _terminate_startup_handle_sync,
)
from chunkhound.daemon.process import DaemonStopRefusedError
from chunkhound.daemon.server import ChunkHoundDaemon
from chunkhound.providers.database import duckdb_provider, serial_executor
from chunkhound.providers.database.duckdb import connection_manager
from chunkhound.providers.database.duckdb.schema_constants import _FILES_TABLE_COLUMNS
from chunkhound.providers.database.duckdb_provider import DuckDBProvider
from chunkhound.providers.database.serial_executor import (
    DatabaseCompactionInProgressError,
    DatabaseOperationTimeoutError,
    DatabaseTemporarilyUnavailableError,
)
from chunkhound.services.rust_pipeline_runner import (
    RustPhaseResult,
    run_rust_indexing_phase,
)
from chunkhound.utils import work_lock
from chunkhound.utils.duckdb_paths import duckdb_compaction_paths

_TIMEOUT = 30
_GRACE = 0.05
_ADDRESS = "tcp:127.0.0.1:49153"
_KILL_CHILD = subprocess.Popen.kill
_CHILD = """
import signal
import sys
import time
from pathlib import Path

from chunkhound.utils import work_lock


def wait_for(name):
    deadline = time.monotonic() + 90
    while not (directory / name).exists():
        if time.monotonic() >= deadline:
            raise TimeoutError(name)
        time.sleep(0.01)


path, directory = map(Path, sys.argv[1:3])
mode = sys.argv[3]
if sys.platform != "win32":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
work_lock.configure(path)
if mode == "holding":
    with work_lock.hold():
        (directory / "ready").touch()
        wait_for("release")
    (directory / "released").touch()
else:
    (directory / "ready").touch()
    if mode == "late":
        wait_for("attempt")
        (directory / "entering").touch()
        with work_lock.hold():
            (directory / "body-ran").touch()
wait_for("exit")
"""
_PROBE = """
import sys
from filelock import FileLock, Timeout

try:
    with FileLock(sys.argv[1], preserve_lock_file=True).acquire(timeout=0):
        pass
except Timeout:
    sys.exit(1)
"""


def _python() -> tuple[str, dict[str, str]]:
    """Use the real interpreter rather than a launcher as the signal target."""
    executable = sys.executable
    if sys.platform == "win32":
        executable = sys._base_executable
    root = Path(__file__).resolve().parents[2]
    python_path = os.pathsep.join([str(root), *sys.path])
    return executable, os.environ | {"PYTHONPATH": python_path}


def _lock_is_busy(path: Path) -> bool:
    """Probe with an independent process and the native file lock backend."""
    executable, env = _python()
    result = subprocess.run(
        [executable, "-c", _PROBE, str(path)],
        env=env,
        timeout=_TIMEOUT,
        check=False,
        capture_output=True,
    )
    assert result.returncode in (0, 1) and not result.stderr, result.stderr
    return result.returncode == 1


def _wait_marker(path: Path, process: subprocess.Popen[bytes]) -> None:
    """Wait for a subprocess checkpoint or report its premature exit."""
    deadline = time.monotonic() + _TIMEOUT
    while not path.exists():
        assert process.poll() is None, f"Child exited before {path.name}"
        assert time.monotonic() < deadline, f"Child did not reach {path.name}"
        time.sleep(0.01)


@contextmanager
def _child(
    directory: Path, path: Path, mode: str = "idle"
) -> Iterator[subprocess.Popen[bytes]]:
    """Run a real signal target until the test releases or stops it."""
    directory.mkdir()
    executable, env = _python()
    child = subprocess.Popen(
        [executable, "-c", _CHILD, str(path), str(directory), mode], env=env
    )
    try:
        _wait_marker(directory / "ready", child)
        yield child
    finally:
        (directory / "release").touch()
        (directory / "exit").touch()
        if child.poll() is None:
            _KILL_CHILD(child)
        child.wait(timeout=_TIMEOUT)


@pytest.fixture
def discovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> DaemonDiscovery:
    monkeypatch.setenv("CHUNKHOUND_DAEMON_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("CHUNKHOUND_DAEMON_REGISTRY_DIR", str(tmp_path / "registry"))
    monkeypatch.setattr(discovery_module, "_unix_socket_root", lambda: tmp_path / "ipc")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    root = tmp_path / "project"
    root.mkdir()
    return DaemonDiscovery(root)


@pytest.fixture
def configured_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(work_lock, "_lock", None)
    monkeypatch.setattr(work_lock, "_holders", 0)
    monkeypatch.setattr(work_lock, "_closed", False)
    path = tmp_path / "work.lock"
    work_lock.configure(path)
    return path


def _publish(discovery: DaemonDiscovery, pid: int) -> None:
    """Advertise a process through both discovery surfaces."""
    discovery.write_lock(pid, _ADDRESS)
    discovery.write_registry_entry(pid, _ADDRESS)


def _killer(
    discovery: DaemonDiscovery, child: subprocess.Popen[bytes], kind: str
) -> Callable[[], None]:
    """Return the stop path under test, publishing only a running daemon."""
    if kind == "startup":
        startup = DaemonStartupHandle(
            child, discovery.get_daemon_log_path(), discovery.get_work_lock_path()
        )

        def stop_startup() -> None:
            """Stop a startup process with no daemon publication."""
            _terminate_startup_handle_sync(startup, timeout=_GRACE)

        return stop_startup

    _publish(discovery, child.pid)

    def stop_published() -> None:
        """Stop a daemon through its real published process identity."""
        assert discovery.stop_daemon(timeout=_GRACE)

    return stop_published


def _before_hard_stop(
    monkeypatch: pytest.MonkeyPatch, kind: str, check: Callable[[], None]
) -> None:
    """Pause at the last point before issuing the real OS hard stop."""
    process_class = subprocess.Popen if kind == "startup" else psutil.Process
    method_name = "terminate" if sys.platform == "win32" else "kill"
    method = getattr(process_class, method_name)

    def observed_stop(process: Any) -> None:
        """Observe the cross-process lock before forwarding the kill."""
        check()
        method(process)

    monkeypatch.setattr(process_class, method_name, observed_stop)


def _during_hard_stop_wait(
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    pid: int,
    check: Callable[[], None],
) -> None:
    """Observe the exit wait without intercepting the independent lock probe."""
    if kind == "startup":
        wait = subprocess.Popen.wait

        def observed_wait(
            process: subprocess.Popen[bytes], timeout: float | None = None
        ) -> int:
            """Observe the wait on the actual signal target."""
            if process.pid == pid:
                check()
            return wait(process, timeout=timeout)

        monkeypatch.setattr(subprocess.Popen, "wait", observed_wait)
        return

    pid_alive = daemon_process.pid_alive

    def observed_status(target_pid: int) -> bool:
        """Observe polling of the actual signal target."""
        if target_pid == pid:
            check()
        return pid_alive(target_pid)

    monkeypatch.setattr(daemon_process, "pid_alive", observed_status)


def _assert_hard_stopped(child: subprocess.Popen[bytes]) -> None:
    """Distinguish a real hard stop from a refusal or a graceful exit."""
    returncode = child.wait(timeout=_TIMEOUT)
    if sys.platform == "win32":
        assert returncode != 0
    else:
        assert returncode == -signal.SIGKILL


@pytest.mark.parametrize("kind", ["published", "startup"])
@pytest.mark.parametrize("preexisting", [False, True])
def test_idle_daemon_is_killed_under_work_lock(
    tmp_path: Path,
    discovery: DaemonDiscovery,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    preexisting: bool,
) -> None:
    path = discovery.get_work_lock_path()
    if preexisting:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    killing = False
    checked_wait = False

    def check_guard() -> None:
        """Require exclusion even when an older daemon made no lock file."""
        nonlocal killing
        assert _lock_is_busy(path)
        killing = True

    def check_wait() -> None:
        """Require exclusion while confirming that the signal took effect."""
        nonlocal checked_wait
        if killing and not checked_wait:
            assert _lock_is_busy(path)
            checked_wait = True

    with _child(tmp_path / "child", path) as child:
        stop = _killer(discovery, child, kind)
        assert path.exists() is preexisting
        with monkeypatch.context() as patch:
            _before_hard_stop(patch, kind, check_guard)
            _during_hard_stop_wait(patch, kind, child.pid, check_wait)
            stop()
        assert checked_wait
        _assert_hard_stopped(child)
        assert discovery.read_lock() is None
        assert not discovery.get_registry_entry_path().exists()
    assert not _lock_is_busy(path)


@pytest.mark.parametrize("kind", ["published", "startup"])
def test_force_kill_keeps_late_work_out(
    tmp_path: Path,
    discovery: DaemonDiscovery,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    path = discovery.get_work_lock_path()
    directory = tmp_path / "child"
    with _child(directory, path, "late") as child:
        stop = _killer(discovery, child, kind)

        def enter_before_kill() -> None:
            """Let the target attempt to enter while the real kill is paused."""
            (directory / "attempt").touch()
            _wait_marker(directory / "entering", child)
            assert _lock_is_busy(path)

        _before_hard_stop(monkeypatch, kind, enter_before_kill)
        stop()
        _assert_hard_stopped(child)
        assert not (directory / "body-ran").exists()


def test_stop_refuses_while_work_is_live(
    tmp_path: Path, discovery: DaemonDiscovery
) -> None:
    path = discovery.get_work_lock_path()
    directory = tmp_path / "child"
    with _child(directory, path, "holding") as child:
        stop = _killer(discovery, child, "published")
        lock_path = discovery.get_lock_path()
        registry_path = discovery.get_registry_entry_path()
        before = (lock_path.read_bytes(), registry_path.read_bytes())
        with pytest.raises(DaemonStopRefusedError, match=f"pid={child.pid}") as refusal:
            stop()
        assert refusal.value.pid == child.pid and child.poll() is None
        assert (lock_path.read_bytes(), registry_path.read_bytes()) == before
        (directory / "release").touch()
        _wait_marker(directory / "released", child)
        stop()
        _assert_hard_stopped(child)
        assert not lock_path.exists() and not registry_path.exists()


@pytest.mark.parametrize("failure", ["timeout", "registry"])
async def test_failed_start_refuses_and_retry_waits_for_child(
    tmp_path: Path,
    discovery: DaemonDiscovery,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    path = discovery.get_work_lock_path()
    directory = tmp_path / "original"
    monkeypatch.setattr(discovery_module, "_STARTUP_TIMEOUT", 0.2)

    async def stop_startup(startup: DaemonStartupHandle) -> None:
        """Keep the startup failure path real with a short grace period."""
        await asyncio.to_thread(_terminate_startup_handle_sync, startup, _GRACE)

    def fail_registry(pid: int, address: str) -> None:
        """Simulate a registry write failure after daemon publication."""
        assert pid > 0 and address
        raise OSError("registry unavailable")

    monkeypatch.setattr(discovery_module, "_terminate_startup_handle", stop_startup)
    connectable = AsyncMock(return_value=failure == "registry")
    monkeypatch.setattr(discovery, "_socket_connectable", connectable)
    if failure == "registry":
        monkeypatch.setattr(discovery, "write_registry_entry", fail_registry)

    with ExitStack() as children:
        log = discovery.get_daemon_log_path()
        original: subprocess.Popen[bytes] | None = None

        def first_spawn(args: object, *, socket_path: str) -> DaemonStartupHandle:
            """Start the worker after the startup gate and publish it if needed."""
            nonlocal original
            original = children.enter_context(_child(directory, path, "holding"))
            if failure == "registry":
                discovery.write_lock(original.pid, socket_path)
            return DaemonStartupHandle(original, log, path)

        spawn = Mock(side_effect=first_spawn)
        monkeypatch.setattr(discovery, "_start_daemon_subprocess", spawn)
        with pytest.raises(DaemonStopRefusedError) as refusal:
            await asyncio.wait_for(discovery.find_or_start_daemon(object()), _TIMEOUT)
        assert original is not None
        refusal.match(rf"pid={original.pid}.*Retry later")
        assert original.poll() is None
        if failure == "timeout":
            assert discovery.read_lock() is None
        else:
            lock = discovery.read_lock()
            assert lock is not None and lock["pid"] == original.pid
            return

        with pytest.raises(RuntimeError, match="earlier.*database; retry later"):
            await asyncio.wait_for(discovery.find_or_start_daemon(object()), _TIMEOUT)
        assert spawn.call_count == 1
        (directory / "release").touch()
        _wait_marker(directory / "released", original)

        def next_spawn(args: object, *, socket_path: str) -> DaemonStartupHandle:
            """Publish the replacement after the original gives up the work lock."""
            assert not _lock_is_busy(path)
            replacement = children.enter_context(_child(tmp_path / "replacement", path))
            discovery.write_lock(replacement.pid, socket_path)
            return DaemonStartupHandle(replacement, log, path)

        spawn.side_effect = next_spawn
        connectable.return_value = True
        monkeypatch.setattr(discovery_module, "_STARTUP_TIMEOUT", 5.0)
        address = await asyncio.wait_for(
            discovery.find_or_start_daemon(object()), _TIMEOUT
        )
        assert spawn.call_count == 2
        lock = discovery.read_lock()
        entry = discovery.read_publication_file(discovery.get_registry_entry_path())
        assert lock is not None and lock["pid"] != original.pid
        assert entry is not None and entry["pid"] == lock["pid"]
        assert entry["socket_path"] == address


def test_stop_preserves_replacement_publication(
    tmp_path: Path, discovery: DaemonDiscovery, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = discovery.get_work_lock_path()
    stop_pid = daemon_process.stop_pid
    with (
        _child(tmp_path / "original", path) as original,
        _child(tmp_path / "replacement", path) as replacement,
    ):
        _publish(discovery, original.pid)

        def stop_then_publish(pid: int, timeout: float, work_lock_path: Path) -> bool:
            """Reproduce the replacement publication before the old stop returns."""
            assert stop_pid(pid, timeout, work_lock_path)
            _publish(discovery, replacement.pid)
            return True

        monkeypatch.setattr(daemon_process, "stop_pid", stop_then_publish)
        assert discovery.stop_daemon(timeout=_GRACE)
        _assert_hard_stopped(original)
        lock = discovery.read_lock()
        entry = discovery.read_publication_file(discovery.get_registry_entry_path())
        assert lock is not None and lock["pid"] == replacement.pid
        assert entry is not None and entry["pid"] == replacement.pid


async def test_start_waits_for_stop_publication_cleanup(
    tmp_path: Path, discovery: DaemonDiscovery, monkeypatch: pytest.MonkeyPatch
) -> None:
    starter = DaemonDiscovery(tmp_path / "project")
    path = discovery.get_work_lock_path()
    cleanup = _Gate()
    starter_checked = asyncio.Event()
    read_lock = discovery.read_lock
    acquire_starter_lock = starter._acquire_starter_lock
    monkeypatch.setattr(discovery_module, "_STARTUP_TIMEOUT", 5.0)

    with (
        _child(tmp_path / "original", path) as original,
        _child(tmp_path / "replacement", path) as replacement,
    ):
        _publish(discovery, original.pid)

        def pause_after_read() -> dict[str, Any] | None:
            """Pause cleanup with the old publication already in hand."""
            lock = read_lock()
            if original.poll() is not None:
                assert lock is not None and lock["pid"] == original.pid
                cleanup.pause()
            return lock

        def observe_starter_check() -> bool:
            """Signal that the second proxy has tried to acquire the real lock."""
            acquired = acquire_starter_lock()
            starter_checked.set()
            return acquired

        def publish_replacement(
            args: object, *, socket_path: str
        ) -> DaemonStartupHandle:
            """Advertise the replacement when the proxy is allowed to start it."""
            starter.write_lock(replacement.pid, socket_path)
            return DaemonStartupHandle(replacement, starter.get_daemon_log_path(), path)

        spawn = Mock(side_effect=publish_replacement)
        monkeypatch.setattr(discovery, "read_lock", pause_after_read)
        monkeypatch.setattr(starter, "_acquire_starter_lock", observe_starter_check)
        monkeypatch.setattr(starter, "_start_daemon_subprocess", spawn)
        monkeypatch.setattr(
            starter, "_socket_connectable", AsyncMock(return_value=True)
        )

        stop = asyncio.create_task(
            asyncio.to_thread(discovery.stop_daemon, timeout=_GRACE)
        )
        start: asyncio.Task[str] | None = None
        try:
            await cleanup.wait()
            start = asyncio.create_task(starter.find_or_start_daemon(object()))
            await asyncio.wait_for(starter_checked.wait(), _TIMEOUT)
            done, _ = await asyncio.wait({start}, timeout=_GRACE)
            assert not done
            spawn.assert_not_called()

            cleanup.release.set()
            assert await asyncio.wait_for(asyncio.shield(stop), _TIMEOUT)
            address = await asyncio.wait_for(start, _TIMEOUT)
            spawn.assert_called_once()
            lock = starter.read_lock()
            entry = starter.read_publication_file(starter.get_registry_entry_path())
            assert lock is not None and lock["pid"] == replacement.pid
            assert entry is not None and entry["pid"] == replacement.pid
            assert lock["socket_path"] == entry["socket_path"] == address
        finally:
            cleanup.release.set()
            if start is not None:
                if not start.done():
                    start.cancel()
                await asyncio.wait_for(
                    asyncio.gather(start, return_exceptions=True), _TIMEOUT
                )
            await asyncio.wait_for(stop, _TIMEOUT)


async def test_busy_starter_lock_times_out_without_spawning(
    tmp_path: Path, discovery: DaemonDiscovery, monkeypatch: pytest.MonkeyPatch
) -> None:
    starter = DaemonDiscovery(tmp_path / "project")
    acquire = Mock(wraps=starter._acquire_starter_lock)
    spawn = Mock()
    monkeypatch.setattr(discovery_module, "_STARTUP_TIMEOUT", 0.3)
    monkeypatch.setattr(starter, "_acquire_starter_lock", acquire)
    monkeypatch.setattr(starter, "_start_daemon_subprocess", spawn)

    assert discovery._acquire_starter_lock()
    try:
        with pytest.raises(RuntimeError, match="did not become reachable within"):
            await asyncio.wait_for(starter.find_or_start_daemon(object()), _TIMEOUT)
        acquire.assert_called()
        spawn.assert_not_called()
    finally:
        discovery._release_starter_lock()


def test_stop_cleans_publication_despite_unrelated_global_startup_lock(
    tmp_path: Path, discovery: DaemonDiscovery
) -> None:
    other = DaemonDiscovery(tmp_path / "other-project")
    with _child(tmp_path / "child", discovery.get_work_lock_path()) as child:
        _publish(discovery, child.pid)
        global_lock = discovery.get_global_startup_lock_path()
        assert other.get_global_startup_lock_path() == global_lock
        assert other._acquire_global_startup_lock()
        try:
            assert discovery.stop_daemon(timeout=_GRACE)
            assert not discovery.get_lock_path().exists()
            assert not discovery.get_registry_entry_path().exists()
        finally:
            other._release_global_startup_lock()


@pytest.mark.parametrize("state", ["other_pid", "unreadable", "corrupt"])
def test_stop_preserves_registry_without_confirmed_owner(
    tmp_path: Path,
    discovery: DaemonDiscovery,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
) -> None:
    with _child(tmp_path / "child", discovery.get_work_lock_path()) as child:
        _publish(discovery, child.pid)
        registry = discovery.get_registry_entry_path()
        if state == "unreadable":
            read = discovery.read_publication_file

            def deny_registry_read(path: Path) -> dict[str, Any] | None:
                """Fail the read without blocking removal at the filesystem."""
                if path == registry:
                    raise PermissionError("registry entry cannot be read")
                return read(path)

            monkeypatch.setattr(discovery, "read_publication_file", deny_registry_read)
        elif state == "other_pid":
            discovery.write_registry_entry(os.getpid(), _ADDRESS)
        elif state == "corrupt":
            registry.write_text("{", encoding="utf-8")

        before = registry.read_bytes()
        assert discovery.stop_daemon(timeout=_GRACE)
        assert not discovery.get_lock_path().exists()
        assert registry.read_bytes() == before


@pytest.mark.parametrize("publication", ["gone", "replaced", "stale"])
async def test_reuse_checks_publication_when_daemon_exits(
    tmp_path: Path,
    discovery: DaemonDiscovery,
    monkeypatch: pytest.MonkeyPatch,
    publication: str,
) -> None:
    path = discovery.get_work_lock_path()
    directory = tmp_path / "original"
    with _child(directory, path) as original:
        _publish(discovery, original.pid)

        async def disconnecting(address: str) -> bool:
            """Let the old daemon finish its shutdown during the IPC probe."""
            assert address == _ADDRESS
            if publication == "gone":
                discovery.remove_lock()
                discovery.remove_registry_entry()
            elif publication == "replaced":
                _publish(discovery, os.getpid())
            (directory / "exit").touch()
            assert await asyncio.to_thread(original.wait, timeout=_TIMEOUT) == 0
            return False

        monkeypatch.setattr(discovery, "_socket_connectable", disconnecting)
        waiting = discovery._reuse_live_daemon(_ADDRESS, _TIMEOUT)
        if publication == "stale":
            with pytest.raises(RuntimeError, match="exited before it became reachable"):
                await asyncio.wait_for(waiting, _TIMEOUT)
        else:
            assert await asyncio.wait_for(waiting, _TIMEOUT) is None


async def test_waiting_proxy_starts_replacement_after_clean_shutdown(
    tmp_path: Path, discovery: DaemonDiscovery, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = discovery.get_work_lock_path()
    directory = tmp_path / "original"
    with _child(directory, path) as original, ExitStack() as children:
        _publish(discovery, original.pid)
        replacement_pid: int | None = None

        async def connectable(address: str) -> bool:
            """Finish the old daemon shutdown during the pending IPC probe."""
            if replacement_pid is not None:
                return True
            discovery.remove_lock()
            discovery.remove_registry_entry()
            (directory / "exit").touch()
            assert await asyncio.to_thread(original.wait, timeout=_TIMEOUT) == 0
            return False

        def spawn(args: object, *, socket_path: str) -> DaemonStartupHandle:
            """Start and publish a single replacement daemon process."""
            nonlocal replacement_pid
            assert replacement_pid is None
            replacement = children.enter_context(_child(tmp_path / "replacement", path))
            replacement_pid = replacement.pid
            discovery.write_lock(replacement_pid, socket_path)
            return DaemonStartupHandle(
                replacement, discovery.get_daemon_log_path(), path
            )

        monkeypatch.setattr(discovery, "_socket_connectable", connectable)
        monkeypatch.setattr(discovery, "_start_daemon_subprocess", spawn)
        address = await asyncio.wait_for(
            discovery.find_or_start_daemon(object()), _TIMEOUT
        )
        lock = discovery.read_lock()
        assert replacement_pid is not None
        assert lock is not None and lock["pid"] == replacement_pid
        assert lock["socket_path"] == address


@pytest.mark.skipif(sys.platform == "win32", reason="Windows uses its temp directory")
def test_work_lock_ignores_posix_discovery_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = []
    for name in ("daemon", "killer"):
        runtime = tmp_path / name
        monkeypatch.setenv("CHUNKHOUND_DAEMON_RUNTIME_DIR", str(runtime / "run"))
        monkeypatch.setenv("CHUNKHOUND_DAEMON_REGISTRY_DIR", str(runtime / "registry"))
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime / "xdg"))
        temp = runtime / "temp"
        temp.mkdir(parents=True)
        monkeypatch.setenv("TMPDIR", str(temp))
        monkeypatch.setattr(tempfile, "tempdir", None)
        paths.append(DaemonDiscovery(tmp_path).get_work_lock_path())
    assert paths[0] == paths[1]
    assert paths[0].parent == discovery_module._unix_socket_root()


async def test_index_does_not_retry_after_kill_refusal(
    tmp_path: Path, discovery: DaemonDiscovery, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "project"
    path = discovery.get_work_lock_path()
    stop_daemon = DaemonDiscovery.stop_daemon

    def short_stop(instance: DaemonDiscovery, timeout: float) -> bool:
        """Exercise the real stop and refusal with a shorter grace period."""
        assert timeout == 10.0
        return stop_daemon(instance, timeout=_GRACE)

    configure = Mock(side_effect=duckdb.IOException("Could not set lock on file"))
    formatter = Mock()
    monkeypatch.setattr(index_command, "configure_registry", configure)
    monkeypatch.setattr(
        index_command, "RichOutputFormatter", Mock(return_value=formatter)
    )
    monkeypatch.setattr(DaemonDiscovery, "ping_daemon", AsyncMock(return_value=False))
    monkeypatch.setattr(DaemonDiscovery, "stop_daemon", short_stop)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr("builtins.input", lambda prompt: "yes")
    monkeypatch.delenv("CHUNKHOUND_MCP_MODE", raising=False)
    monkeypatch.delenv("CHUNKHOUND_NO_PROMPTS", raising=False)
    args = argparse.Namespace(
        path=root, verbose=False, include=None, exclude=None, no_embeddings=True
    )
    config = Config(target_dir=root, database={"path": root / "chunks.db"})
    with _child(tmp_path / "child", path, "holding") as child:
        _publish(discovery, child.pid)
        with pytest.raises(SystemExit) as exit_info:
            await asyncio.wait_for(index_command.run_command(args, config), _TIMEOUT)
        assert exit_info.value.code == 1 and child.poll() is None
        configure.assert_called_once()
        message = "\n".join(call.args[0] for call in formatter.error.call_args_list)
        assert f"pid={child.pid}" in message
        assert "Retry later" in message and "by hand" in message
        formatter.success.assert_not_called()


class _Gate:
    """Pause an in-flight worker until the test has inspected its state."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

    def pause(self) -> None:
        """Announce entry and wait for permission to continue."""
        self.entered.set()
        assert self.release.wait(_TIMEOUT), "Worker was not released"

    async def wait(self) -> None:
        """Wait for the worker checkpoint without blocking the event loop."""
        assert await asyncio.to_thread(self.entered.wait, _TIMEOUT), (
            "Worker did not enter"
        )


async def test_overlapping_holders_release_in_other_thread(
    configured_lock: Path,
) -> None:
    first = _Gate()
    second = _Gate()

    def hold_work(gate: _Gate) -> None:
        """Delay release while holding daemon database admission open."""
        with work_lock.hold():
            gate.pause()

    workers = [asyncio.create_task(asyncio.to_thread(hold_work, first))]
    try:
        await first.wait()
        workers.append(asyncio.create_task(asyncio.to_thread(hold_work, second)))
        await second.wait()
        assert _lock_is_busy(configured_lock)
        first.release.set()
        await asyncio.wait_for(asyncio.shield(workers[0]), _TIMEOUT)
        assert _lock_is_busy(configured_lock)
    finally:
        first.release.set()
        second.release.set()
        await asyncio.wait_for(asyncio.gather(*workers), _TIMEOUT)
    assert configured_lock.exists() and not _lock_is_busy(configured_lock)


@pytest.fixture
async def indexed_db(
    tmp_path: Path, configured_lock: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[DuckDBProvider]:
    monkeypatch.setattr(serial_executor, "COMPACT_SAMPLE_INTERVAL", 0)
    db = DuckDBProvider(tmp_path / "chunks.db", base_directory=tmp_path)
    try:
        await asyncio.wait_for(asyncio.to_thread(db.connect), _TIMEOUT)
        db.execute_query("INSERT INTO files (path, name) VALUES ('keep.py', 'keep')")
        yield db
    finally:
        await asyncio.wait_for(asyncio.to_thread(db.close), _TIMEOUT)


def _pause_copy(
    db: DuckDBProvider, monkeypatch: pytest.MonkeyPatch, gate: _Gate
) -> None:
    """Pause compaction while it is copying the real on-disk database."""
    copy_data = db._compact_copy_data

    def blocked_copy(backup: Path, compacted: Path, state: dict[str, Any]) -> None:
        """Let the test inspect the lock while the live file is moved aside."""
        gate.pause()
        copy_data(backup, compacted, state)

    monkeypatch.setattr(db, "_compact_copy_data", blocked_copy)


@pytest.mark.parametrize("stage", ["copy", "restore"])
async def test_compaction_keeps_guard_through_copy_and_restore(
    configured_lock: Path,
    indexed_db: DuckDBProvider,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
) -> None:
    db_path = Path(indexed_db.db_path)
    paths = duckdb_compaction_paths(db_path)
    gate = _Gate()
    replace = duckdb_provider._atomic_replace

    def fail_swap_then_pause_restore(src: Path | str, dst: Path | str) -> None:
        """Fail the staged file swap but allow recovery of the original."""
        if src == paths.compact_new:
            raise OSError("compaction swap failed")
        if src == paths.compact_backup:
            gate.pause()
        replace(src, dst)

    if stage == "restore":
        monkeypatch.setattr(
            duckdb_provider, "_atomic_replace", fail_swap_then_pause_restore
        )
    else:
        _pause_copy(indexed_db, monkeypatch, gate)
    compaction = asyncio.create_task(indexed_db.compact_database_async())
    try:
        await gate.wait()
        assert paths.compact_backup.exists() and _lock_is_busy(configured_lock)
    finally:
        gate.release.set()
        if stage == "restore":
            with pytest.raises(OSError, match="compaction swap failed"):
                await asyncio.wait_for(compaction, _TIMEOUT)
        else:
            assert await asyncio.wait_for(compaction, _TIMEOUT) > 0
    assert not _lock_is_busy(configured_lock)
    assert indexed_db.execute_query("SELECT path FROM files") == [{"path": "keep.py"}]


async def test_refused_compaction_releases_guard(
    configured_lock: Path, indexed_db: DuckDBProvider
) -> None:
    indexed_db.refuse_new_compactions()
    with pytest.raises(DatabaseTemporarilyUnavailableError, match="refused"):
        await asyncio.wait_for(indexed_db.compact_database_async(), _TIMEOUT)
    assert not _lock_is_busy(configured_lock)


def _seed_legacy_database(path: Path) -> None:
    """Write persistent rows in a schema that requires rebuilding on connect."""
    columns = _FILES_TABLE_COLUMNS.replace(
        " PRIMARY KEY DEFAULT nextval('files_id_seq')", ""
    )
    with duckdb.connect(str(path)) as conn:
        conn.execute(f"CREATE TABLE files ({columns})")
        conn.execute(
            "INSERT INTO files (id, path, name) VALUES (10, 'keep.py', 'keep')"
        )
        conn.execute("CHECKPOINT")


class _RebuildProbe:
    """Wrap a real connection at the destructive statement boundary."""

    def __init__(
        self, connection: duckdb.DuckDBPyConnection, gate: _Gate, fail: bool
    ) -> None:
        self.connection = connection
        self.gate = gate
        self.fail = fail

    def execute(self, query: str, *args: Any) -> duckdb.DuckDBPyConnection:
        """Pause after the drop and optionally fail after the rows are restored."""
        result = self.connection.execute(query, *args)
        if query == 'DROP TABLE "files"':
            self.gate.pause()
        if self.fail and query.startswith('INSERT INTO "files"'):
            raise RuntimeError("rebuild interrupted")
        return result

    def __getattr__(self, name: str) -> Any:
        """Forward connection operations unrelated to the rebuild."""
        return getattr(self.connection, name)


@pytest.mark.parametrize("fail", [False, True])
async def test_schema_rebuild_guard_outlives_executor_wait(
    tmp_path: Path,
    configured_lock: Path,
    monkeypatch: pytest.MonkeyPatch,
    fail: bool,
) -> None:
    db_path = tmp_path / "chunks.db"
    _seed_legacy_database(db_path)
    db = DuckDBProvider(db_path, base_directory=tmp_path)
    gate = _Gate()
    create = db._create_connection
    resolve_timeout = db._executor.resolve_timeout
    short_deadline_used = False

    def wrap_connection() -> _RebuildProbe:
        """Observe SQL on the real executor connection, not the caller's handle."""
        return _RebuildProbe(create(), gate, fail)

    def connect_timeout(operation: str) -> float:
        """Start the first short caller deadline only after the table is gone."""
        nonlocal short_deadline_used
        if operation != "connect" or fail or short_deadline_used:
            return resolve_timeout(operation)
        assert gate.entered.wait(_TIMEOUT), "Schema rebuild did not drop the table"
        short_deadline_used = True
        return _GRACE

    monkeypatch.setattr(db, "_create_connection", wrap_connection)
    monkeypatch.setattr(db._executor, "resolve_timeout", connect_timeout)
    connect = asyncio.create_task(asyncio.to_thread(db.connect))
    try:
        try:
            await gate.wait()
            if not fail:
                with pytest.raises(DatabaseOperationTimeoutError) as timeout:
                    await asyncio.wait_for(asyncio.shield(connect), _TIMEOUT)
                assert timeout.value.may_still_complete
            assert _lock_is_busy(configured_lock)
        finally:
            gate.release.set()
            if fail:
                with pytest.raises(RuntimeError, match="rebuild interrupted"):
                    await asyncio.wait_for(connect, _TIMEOUT)
            elif not connect.done():
                with pytest.raises(DatabaseOperationTimeoutError):
                    await asyncio.wait_for(connect, _TIMEOUT)
        query = "SELECT id, path FROM files"
        assert await asyncio.wait_for(
            asyncio.to_thread(db.execute_query, query), _TIMEOUT
        ) == [{"id": 10, "path": "keep.py"}]
        assert not _lock_is_busy(configured_lock)
    finally:
        await asyncio.wait_for(asyncio.to_thread(db.close), _TIMEOUT)


@pytest.mark.parametrize("fail", [False, True])
async def test_recovery_holds_guard_but_extensions_do_not(
    tmp_path: Path,
    configured_lock: Path,
    monkeypatch: pytest.MonkeyPatch,
    fail: bool,
) -> None:
    db_path = tmp_path / "chunks.db"
    backup = duckdb_compaction_paths(db_path).compact_backup
    _seed_legacy_database(backup)
    manager = connection_manager.DuckDBConnectionManager(db_path)
    recovery = _Gate()
    extensions = _Gate()
    promote = connection_manager._rename_db_with_wal
    load = manager._load_extensions

    def paused_promotion(src: Path, dst: Path) -> None:
        """Observe protection during the actual recovery rename."""
        assert (src, dst) == (backup, db_path)
        recovery.pause()
        promote(src, dst)
        if fail:
            raise OSError("recovery rename failed")

    def paused_load() -> None:
        """Pause at the extension load where network installation can stall."""
        extensions.pause()
        load()

    monkeypatch.setattr(connection_manager, "_rename_db_with_wal", paused_promotion)
    monkeypatch.setattr(manager, "_load_extensions", paused_load)
    connect = asyncio.create_task(asyncio.to_thread(manager.connect))
    try:
        try:
            await recovery.wait()
            assert _lock_is_busy(configured_lock)
            if not fail:
                recovery.release.set()
                await extensions.wait()
                assert not _lock_is_busy(configured_lock)
        finally:
            recovery.release.set()
            extensions.release.set()
            if fail:
                with pytest.raises(RuntimeError, match="recovery rename failed"):
                    await asyncio.wait_for(connect, _TIMEOUT)
            else:
                await asyncio.wait_for(connect, _TIMEOUT)
        assert not _lock_is_busy(configured_lock)
    finally:
        if manager.is_connected:
            await asyncio.wait_for(asyncio.to_thread(manager.disconnect), _TIMEOUT)


async def _scan(db: DuckDBProvider, root: Path) -> RustPhaseResult:
    """Exercise the normal Python-to-native database handoff."""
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


async def test_native_error_releases_guard_before_reconnect(
    tmp_path: Path,
    configured_lock: Path,
    indexed_db: DuckDBProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import chunkhound_native as native

    gate = _Gate()
    connect = indexed_db.connect
    set_ownership = indexed_db.set_rust_pipeline_in_progress

    def publish_ownership(active: bool) -> None:
        """Require exclusion at both ends of native database ownership."""
        assert _lock_is_busy(configured_lock)
        set_ownership(active)

    def native_run(**kwargs: Any) -> None:
        """Pause in native work and raise when the test lets it finish."""
        gate.pause()
        raise RuntimeError("native run failed")

    def reconnect() -> None:
        """Require the reconnect to start outside the native guard."""
        assert not _lock_is_busy(configured_lock)
        connect()

    monkeypatch.setattr(
        native, "IndexingPipeline", lambda config: SimpleNamespace(run=native_run)
    )
    monkeypatch.setattr(indexed_db, "set_rust_pipeline_in_progress", publish_ownership)
    monkeypatch.setattr(indexed_db, "connect", reconnect)
    scan = asyncio.create_task(_scan(indexed_db, tmp_path))
    try:
        await gate.wait()
        assert _lock_is_busy(configured_lock)
    finally:
        gate.release.set()
        with pytest.raises(RustPipelineError, match="native run failed"):
            await asyncio.wait_for(scan, _TIMEOUT)
    assert indexed_db.is_connected and not _lock_is_busy(configured_lock)


async def test_failed_rust_release_does_not_unlock_compaction(
    tmp_path: Path,
    configured_lock: Path,
    indexed_db: DuckDBProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import chunkhound_native as native

    gate = _Gate()
    _pause_copy(indexed_db, monkeypatch, gate)
    native_start = Mock(
        side_effect=AssertionError("Rust cannot start after release failed")
    )
    monkeypatch.setattr(native, "IndexingPipeline", native_start)
    compaction = asyncio.create_task(indexed_db.compact_database_async())
    try:
        await gate.wait()
        with pytest.raises(DatabaseCompactionInProgressError):
            await asyncio.wait_for(_scan(indexed_db, tmp_path), _TIMEOUT)
        native_start.assert_not_called()
        assert not indexed_db.is_rust_pipeline_in_progress()
        assert _lock_is_busy(configured_lock)
    finally:
        gate.release.set()
        assert await asyncio.wait_for(compaction, _TIMEOUT) > 0
    assert not _lock_is_busy(configured_lock)


def _uninitialized_daemon(root: Path) -> ChunkHoundDaemon:
    """Construct the daemon without publishing services or starting transports."""
    config = Config(
        target_dir=root,
        database={"path": root / "chunks.db"},
        embeddings_disabled=True,
    )
    return ChunkHoundDaemon(config, args=None, socket_path=_ADDRESS, project_dir=root)


async def test_drain_waits_without_services_and_closes_admission(
    tmp_path: Path, configured_lock: Path
) -> None:
    daemon = _uninitialized_daemon(tmp_path)
    assert daemon.services is None
    with work_lock.hold():
        drain = asyncio.create_task(daemon._drain_database_work())
        await asyncio.sleep(0)
        was_waiting = not drain.done()
    await asyncio.wait_for(drain, _TIMEOUT)
    assert was_waiting and not _lock_is_busy(configured_lock)
    with (
        pytest.raises(DatabaseTemporarilyUnavailableError, match="shutting down"),
        work_lock.hold(),
    ):
        pytest.fail("Work admitted after draining")


async def test_late_connect_cannot_rebuild_after_drain(
    tmp_path: Path, configured_lock: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    daemon = _uninitialized_daemon(tmp_path)
    db_path = tmp_path / "chunks.db"
    _seed_legacy_database(db_path)
    db = DuckDBProvider(db_path, base_directory=tmp_path)
    gate = _Gate()
    load = db._connection_manager._load_extensions

    def late_load() -> None:
        """Keep the connection between guarded recovery and schema initialization."""
        gate.pause()
        load()

    monkeypatch.setattr(db._connection_manager, "_load_extensions", late_load)
    connect = asyncio.create_task(asyncio.to_thread(db.connect))
    try:
        try:
            await gate.wait()
            await asyncio.wait_for(daemon._drain_database_work(), _GRACE + 0.5)
            assert not _lock_is_busy(configured_lock)
        finally:
            gate.release.set()
            with pytest.raises(
                DatabaseTemporarilyUnavailableError, match="shutting down"
            ):
                await asyncio.wait_for(connect, _TIMEOUT)
        assert not db.is_connected
    finally:
        await asyncio.wait_for(asyncio.to_thread(db.close), _TIMEOUT)

    with duckdb.connect(str(db_path)) as conn:
        assert conn.execute("SELECT id, path FROM files").fetchall() == [
            (10, "keep.py")
        ]
        assert (
            conn.execute(
                "SELECT table_name FROM duckdb_constraints() "
                "WHERE table_name = 'files' AND constraint_type = 'PRIMARY KEY'"
            ).fetchall()
            == []
        )
        assert (
            conn.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_name = 'schema_version'"
            ).fetchall()
            == []
        )
