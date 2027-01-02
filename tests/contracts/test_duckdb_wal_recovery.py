"""Verify DuckDB opens recover committed writes or preserve the WAL for recovery."""

import json
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
from typing import Any

import duckdb
import pytest

from chunkhound.providers.database import serial_executor
from chunkhound.providers.database.duckdb.connection_manager import (
    DuckDBConnectionManager,
)
from chunkhound.providers.database.duckdb_provider import DuckDBProvider
from tests.contracts.embedding_batch_crash_writer import (
    DB_NAME,
    WAL_READY,
    WAL_SNAPSHOT_NAME,
    age_wal,
    wal_snapshot,
)
from tests.contracts.test_embedding_batch_crash_recovery import (
    _REPO_ROOT,
    _backup,
    _crash_writer,
    _wal,
    _writer_command,
)
from tests.contracts.test_embedding_batch_hnsw_growth import _open_provider


def _read_snapshots(path: Path) -> dict[str, Any]:
    return json.loads((path.parent / WAL_SNAPSHOT_NAME).read_text(encoding="utf-8"))


@pytest.fixture
def db_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Prepare a database path without background compaction."""
    monkeypatch.setattr(serial_executor, "COMPACT_SAMPLE_INTERVAL", 0)
    return tmp_path / DB_NAME


@pytest.fixture
def crashed_db(db_path: Path, request: pytest.FixtureRequest) -> Path:
    """Leave committed writes in an unclosed WAL, optionally in a named directory."""
    directory = getattr(request, "param", None)
    if directory is not None:
        db_path = db_path.parent / directory / db_path.name
        db_path.parent.mkdir()
    _crash_writer(db_path, "wal_recovery")
    return db_path


def _patch_statements(
    patch: pytest.MonkeyPatch, failures: dict[str, duckdb.Error]
) -> list[tuple[str, duckdb.Error]]:
    """Inject errors only for the selected statements and record DuckDB failures."""
    connect = duckdb.connect
    errors: list[tuple[str, duckdb.Error]] = []

    class Connection:
        def __init__(self, real: duckdb.DuckDBPyConnection):
            self.real = real

        def execute(self, sql: str, *args: Any, **kwargs: Any) -> Any:
            try:
                if sql in failures:
                    raise failures[sql]
                return self.real.execute(sql, *args, **kwargs)
            except duckdb.Error as error:
                errors.append((sql, error))
                raise

        def __getattr__(self, name: str) -> Any:
            return getattr(self.real, name)

    def wrapped_connect(*args: Any, **kwargs: Any) -> Connection:
        return Connection(connect(*args, **kwargs))

    patch.setattr(duckdb, "connect", wrapped_connect)
    return errors


@contextmanager
def _live_writer(path: Path) -> Iterator[None]:
    """Wait for a live writer's WAL and kill the writer on every exit path."""
    writer = subprocess.Popen(
        _writer_command(path, "live_wal"),
        cwd=_REPO_ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        stdout = writer.stdout
        assert stdout is not None
        ready: Queue[str] = Queue()
        # Pipe reads cannot be selected with a timeout on Windows.
        Thread(target=lambda: ready.put(stdout.readline()), daemon=True).start()
        try:
            line = ready.get(timeout=120)
        except Empty:
            pytest.fail("Live WAL writer did not signal readiness within 120 seconds")
        assert line.strip() == WAL_READY
        yield
    finally:
        writer.kill()
        writer.wait(timeout=10)
        if writer.stdin is not None:
            writer.stdin.close()
        if writer.stdout is not None:
            writer.stdout.close()


@pytest.mark.parametrize("aged", [False, True], ids=["recent", "25-hours-old"])
def test_missing_vss_preserves_wal_for_retry(
    crashed_db: Path, aged: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    wal = _wal(crashed_db)
    if aged:
        age_wal(wal)
    before_main, before_wal = crashed_db.read_bytes(), wal.read_bytes()
    expected = _read_snapshots(crashed_db)["committed"]

    with monkeypatch.context() as patch:
        _patch_statements(
            patch,
            {
                "LOAD vss": duckdb.IOException("vss is not installed"),
                "INSTALL vss": duckdb.IOException("extension download unavailable"),
            },
        )
        with pytest.raises(RuntimeError) as raised, _open_provider(crashed_db):
            pytest.fail("Opening with missing VSS should fail before WAL replay")

    message = str(raised.value)
    assert type(raised.value) is RuntimeError
    assert message.startswith("Make the DuckDB `vss` extension available and retry.")
    assert str(wal) in message
    assert "was not changed" in message
    assert "extension download unavailable" in message
    assert "move" not in message.replace(str(wal), "").lower()
    assert crashed_db.read_bytes() == before_main
    assert wal.read_bytes() == before_wal
    assert not _backup(crashed_db).exists()
    with _open_provider(crashed_db) as db:
        assert wal_snapshot(db) == expected


@pytest.mark.parametrize(
    "directory",
    ["regular", "Failure while replaying WAL file"],
    ids=["regular-path", "replay-text-in-path"],
)
def test_other_process_with_aged_wal_keeps_its_lock_and_rows(
    db_path: Path, directory: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = db_path.parent / directory / db_path.name
    db_path.parent.mkdir()
    wal = _wal(db_path)
    with _live_writer(db_path):
        expected = _read_snapshots(db_path)["committed"]
        size = wal.stat().st_size
        assert size > 0
        with monkeypatch.context() as patch:
            errors = _patch_statements(
                patch, {"INSTALL vss": duckdb.IOException("unexpected install")}
            )
            with pytest.raises(duckdb.IOException) as raised, _open_provider(db_path):
                pytest.fail("A second process should not acquire the writer's lock")
        message = str(raised.value)
        assert (
            "Conflicting lock is held" in message
            or "being used by another process" in message
            or "File is already open in" in message
        )
        assert "chunkhound index" not in message
        assert all(sql != "INSTALL vss" for sql, _ in errors)
        assert wal.stat().st_size == size

    with _open_provider(db_path) as db:
        assert wal_snapshot(db) == expected


def test_two_providers_in_one_process_keep_the_aged_wal(db_path: Path) -> None:
    # The writer checks both providers and exits with both still open.
    _crash_writer(db_path, "shared_wal")
    expected = _read_snapshots(db_path)["committed"]

    assert _wal(db_path).exists()
    with _open_provider(db_path) as db:
        assert wal_snapshot(db) == expected


def _assert_wal_replay_error(error: RuntimeError, wal: Path) -> None:
    """Check the recovery steps and the preserved DuckDB cause."""
    cause = error.__cause__
    assert type(error) is RuntimeError
    assert isinstance(cause, duckdb.Error)
    assert "Failure while replaying WAL file" in str(cause)
    message = str(error)
    assert message.count(str(wal)) == 1
    assert message == (
        "Check free memory, file permissions, disk space and DuckDB's temporary "
        "directory, then retry. If opening still fails, stop ChunkHound, move the "
        "WAL file aside, and scan again with `chunkhound index`. "
        "The WAL file was not changed. "
        "Changes that exist only in it will be missing until the scan. "
        f"DuckDB error: {cause}"
    )


@pytest.mark.parametrize(
    ("aged", "damage_header"),
    [(False, False), (True, False), (False, True)],
    ids=["recent", "25-hours-old", "untyped-replay-error"],
)
def test_unreadable_wal_is_preserved(
    crashed_db: Path, aged: bool, damage_header: bool
) -> None:
    wal = _wal(crashed_db)
    damaged = bytearray(wal.read_bytes())
    if damage_header:
        damaged[5] = 3
    else:
        damaged[-1] ^= 0xFF
    wal.write_bytes(damaged)
    if aged:
        age_wal(wal)
    before_main = crashed_db.read_bytes()
    db = DuckDBProvider(db_path=crashed_db, base_directory=crashed_db.parent)

    try:
        with pytest.raises(RuntimeError) as raised:
            db._open()
    finally:
        db.disconnect(skip_checkpoint=True)

    _assert_wal_replay_error(raised.value, wal)
    if damage_header:
        assert str(raised.value.__cause__).startswith(
            "Failure while replaying WAL file"
        )
    assert crashed_db.read_bytes() == before_main
    assert wal.read_bytes() == damaged
    assert not _backup(crashed_db).exists()


@pytest.mark.parametrize(
    ("limit", "crashed_db", "block_temp_directory"),
    [
        ("1MB", None, False),
        ("4MB", None, False),
        ("4MB", "already attached", False),
        ("10MB", "long-wal-path-" + "x" * 90, True),
    ],
    indirect=["crashed_db"],
    ids=["1MB", "4MB", "held-text-in-path", "blocked-temp-directory"],
)
def test_external_replay_failure_keeps_healthy_wal_for_retry(
    crashed_db: Path,
    limit: str,
    block_temp_directory: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wal = _wal(crashed_db)
    before_main, before_wal = crashed_db.read_bytes(), wal.read_bytes()
    expected = _read_snapshots(crashed_db)["committed"]
    connect = duckdb.connect
    direct_opens = 0

    def limited_connect(
        database: str | Path = ":memory:", *args: Any, **kwargs: Any
    ) -> duckdb.DuckDBPyConnection:
        nonlocal direct_opens
        if Path(database) == crashed_db:
            direct_opens += 1
        connection = connect(database, *args, **kwargs)
        connection.execute(f"SET memory_limit='{limit}'")
        return connection

    db = DuckDBProvider(db_path=crashed_db, base_directory=crashed_db.parent)
    try:
        with monkeypatch.context() as patch:
            if block_temp_directory:
                (tmp_path / ".tmp").touch()
                patch.chdir(tmp_path)
            patch.setattr(duckdb, "connect", limited_connect)
            with pytest.raises(RuntimeError) as raised:
                db._open()
            if block_temp_directory:
                with (
                    pytest.raises(RuntimeError) as public_raised,
                    _open_provider(crashed_db),
                ):
                    pytest.fail("Opening with a blocked .tmp should fail")
                assert str(public_raised.value) == str(raised.value)
    finally:
        db.disconnect(skip_checkpoint=True)

    _assert_wal_replay_error(raised.value, wal)
    expected_cause_text = ".tmp" if block_temp_directory else "SET memory_limit="
    assert expected_cause_text in str(raised.value.__cause__)
    assert direct_opens == 0
    assert crashed_db.read_bytes() == before_main
    assert wal.read_bytes() == before_wal
    assert not _backup(crashed_db).exists()
    with _open_provider(crashed_db) as recovered:
        assert wal_snapshot(recovered) == expected


def test_direct_writable_open_reports_replay_failure(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wal = _wal(db_path)
    failure = duckdb.IOException(f'IO Error: Failure while replaying WAL file "{wal}"')
    manager = DuckDBConnectionManager(db_path)

    def fail_connect(database: str, *, read_only: bool) -> duckdb.DuckDBPyConnection:
        assert database == str(db_path)
        assert not read_only
        raise failure

    monkeypatch.setattr(duckdb, "connect", fail_connect)
    with pytest.raises(RuntimeError) as raised:
        manager.connect()

    _assert_wal_replay_error(raised.value, wal)
    assert raised.value.__cause__ is failure


def test_wal_with_torn_tail_replays_earlier_batches(crashed_db: Path) -> None:
    wal = _wal(crashed_db)
    wal.write_bytes(wal.read_bytes()[:-1])
    snapshots = _read_snapshots(crashed_db)
    assert snapshots["before_tail"] != snapshots["committed"]

    with _open_provider(crashed_db) as db:
        assert wal_snapshot(db) == snapshots["before_tail"]


def test_failed_checkpoint_keeps_wal_and_rows_deletable(
    crashed_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wal = _wal(crashed_db)
    before_wal = wal.read_bytes()
    snapshots = _read_snapshots(crashed_db)
    failure = duckdb.IOException("checkpoint failed")
    db = DuckDBProvider(db_path=crashed_db, base_directory=crashed_db.parent)

    # Public readiness rebuilds exceptions; check identity at the open boundary.
    try:
        with monkeypatch.context() as patch:
            _patch_statements(patch, {"CHECKPOINT validation_db": failure})
            with pytest.raises(duckdb.IOException) as raised:
                db._open()
    finally:
        db.disconnect(skip_checkpoint=True)

    assert raised.value is failure
    assert wal.read_bytes() == before_wal
    with _open_provider(crashed_db) as db:
        assert wal_snapshot(db) == snapshots["committed"]
        assert db.delete_files_batch(["sample_1.py", "sample_2.py"]) == 2
        assert wal_snapshot(db) == snapshots["baseline"]


def test_invalid_database_keeps_wal_and_raises_duckdb_error(
    crashed_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wal = _wal(crashed_db)
    before_wal = wal.read_bytes()
    invalid_main = b"not a DuckDB database"
    crashed_db.write_bytes(invalid_main)
    errors = _patch_statements(monkeypatch, {})
    db = DuckDBProvider(db_path=crashed_db, base_directory=crashed_db.parent)

    try:
        with pytest.raises(duckdb.IOException) as raised:
            db._open()
    finally:
        db.disconnect(skip_checkpoint=True)

    attach_error = next(error for sql, error in errors if sql.startswith("ATTACH "))
    assert raised.value is attach_error
    message = str(raised.value)
    assert "not a valid DuckDB database file" in message
    assert "move" not in message.replace(str(crashed_db), "").lower()
    assert crashed_db.read_bytes() == invalid_main
    assert wal.read_bytes() == before_wal
    assert not _backup(crashed_db).exists()
