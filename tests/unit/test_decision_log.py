"""Contracts for opt-in, local-only decision logging."""

import asyncio
import json
import multiprocessing
import os
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from multiprocessing.synchronize import Event
from pathlib import Path
from types import SimpleNamespace

import pytest
from loguru import logger
from pydantic import ValidationError

from chunkhound.core import decision_log
from chunkhound.core.config.config import Config
from chunkhound.core.config.database_config import DatabaseConfig
from chunkhound.core.config.decision_log_config import DecisionLogConfig
from chunkhound.version import __version__


@pytest.fixture(autouse=True)
def reset_decision_log(tmp_path):
    decision_log.configure(None, tmp_path)
    yield
    decision_log.configure(None, tmp_path)


def enable(tmp_path, **kwargs):
    decision_log.configure(
        SimpleNamespace(decision_log=DecisionLogConfig(enabled=True, **kwargs)),
        tmp_path,
    )
    return tmp_path / ".chunkhound" / "decisions.jsonl"


@pytest.mark.parametrize(
    "config",
    [None, SimpleNamespace(), SimpleNamespace(decision_log=DecisionLogConfig())],
)
def test_disabled_log_creates_nothing(tmp_path, config):
    enable(tmp_path)
    decision_log.configure(config, tmp_path)
    assert not decision_log.is_enabled()
    decision_log.record("search", {"query": "raw query"})
    assert list(tmp_path.iterdir()) == []


def test_records_are_jsonl_with_common_fields_and_raw_payload(tmp_path):
    path = enable(tmp_path)
    assert decision_log.is_enabled()
    assert not path.parent.exists()
    decision_log.record(
        "search", {"query": "waarom?\nvolgende regel", "path": Path("example")}
    )
    decision_log.record(
        "search", {"schema_version": 999, "event": "spoofed", "tool": "spoofed"}
    )
    records = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(records) == 2
    assert records[0]["query"] == "waarom?\nvolgende regel"
    assert records[0]["path"] == "example"
    for item in records:
        assert item["schema_version"] == 1
        assert item["event"] == "search"
        assert item["tool"] == "search"
        assert item["trace_id"]
        assert item["parent_trace_id"] is None
        assert item["chunkhound_version"] == __version__
        assert datetime.fromisoformat(item["ts"]).tzinfo == timezone.utc
    assert records[0]["trace_id"] != records[1]["trace_id"]


def test_nested_traces_link_and_restore_even_after_exception(tmp_path):
    path = enable(tmp_path)
    with decision_log.trace() as outer:
        decision_log.record("outer", {})
        with pytest.raises(ValueError, match="caller failure"):
            with decision_log.trace() as inner:
                decision_log.record("inner", {})
                raise ValueError("caller failure")
        decision_log.record("outer_again", {})
    decision_log.record("outside", {})
    first, nested, restored, outside = map(json.loads, path.read_text().splitlines())
    assert first["trace_id"] == restored["trace_id"] == outer
    assert first["parent_trace_id"] is None
    assert nested["trace_id"] == inner != outer
    assert nested["parent_trace_id"] == outer
    assert outside["trace_id"] not in (outer, inner)
    assert outside["parent_trace_id"] is None
    assert all(item["tool"] == "search" for item in (first, nested, restored, outside))


def test_concurrent_tasks_inherit_parent_without_leaking_traces(tmp_path):
    path = enable(tmp_path)

    async def child():
        with decision_log.trace():
            await asyncio.sleep(0)
            decision_log.record("child", {})

    async def run():
        with decision_log.trace(tool="websearch") as parent:
            await asyncio.gather(child(), child())
            decision_log.record("parent", {"tool": "spoofed"})
        decision_log.record("outside", {})
        return parent

    parent = asyncio.run(run())
    first, second, last, outside = map(json.loads, path.read_text().splitlines())
    assert first["parent_trace_id"] == second["parent_trace_id"] == parent
    assert first["trace_id"] != second["trace_id"]
    assert last["trace_id"] == parent
    assert last["parent_trace_id"] is None
    assert first["tool"] == second["tool"] == last["tool"] == "websearch"
    assert outside["tool"] == "search"


def test_unwritable_path_does_not_fail_or_print(tmp_path, capsys):
    blocker = tmp_path / ".chunkhound" / "not-a-directory"
    blocker.parent.mkdir()
    blocker.write_text("file")
    enable(tmp_path, path=blocker / "decisions.jsonl")
    assert decision_log.is_enabled()
    decision_log.record("search", {})
    assert blocker.read_text() == "file"
    assert capsys.readouterr().out == ""


def test_serialization_failure_does_not_break_later_records(tmp_path):
    path = enable(tmp_path)
    circular = {}
    circular["self"] = circular
    decision_log.record("invalid", circular)
    decision_log.record("valid", {})
    assert [json.loads(line)["event"] for line in path.read_text().splitlines()] == [
        "valid"
    ]


@pytest.mark.parametrize("absolute", [False, True])
def test_custom_log_inside_chunkhound_rotates_one_generation(tmp_path, absolute):
    path = tmp_path / ".chunkhound" / "logs" / "d.jsonl"
    enable(
        tmp_path,
        path=path if absolute else path.relative_to(tmp_path),
        max_size_mb=1,
    )
    assert decision_log.is_enabled()
    assert not path.parent.exists()
    backup = path.with_name(path.name + ".1")
    payload = {"query": "x" * (1024 * 1024)}
    decision_log.record("first", payload)
    assert path.stat().st_size > 1024 * 1024
    decision_log.record("second", payload)
    assert json.loads(backup.read_text())["event"] == "first"
    assert json.loads(path.read_text())["event"] == "second"
    decision_log.record("third", {})
    assert json.loads(backup.read_text())["event"] == "second"
    assert json.loads(path.read_text())["event"] == "third"
    assert sorted(p.name for p in path.parent.iterdir()) == [
        "d.jsonl",
        "d.jsonl.1",
        "d.jsonl.lock",
    ]


def _hold_sidecar(lock_path: Path, acquired: Event, release: Event) -> None:
    """Hold the sidecar until the parent signals release."""
    with decision_log._file_lock(lock_path):
        acquired.set()
        if not release.wait(30):
            raise TimeoutError("sidecar holder was not released")


@contextmanager
def _stalled_sidecar(path: Path) -> Iterator[None]:
    """Keep another process in the critical section for the caller's checks."""
    context = multiprocessing.get_context("spawn")
    acquired, release = context.Event(), context.Event()
    process = context.Process(
        target=_hold_sidecar,
        args=(path.with_name(path.name + ".lock"), acquired, release),
    )
    process.start()
    try:
        assert acquired.wait(30), "holder did not acquire the sidecar lock"
        yield
    finally:
        release.set()
        process.join(30)
        if process.is_alive():
            process.terminate()
            process.join(1)
    assert process.exitcode == 0


def test_stalled_sidecar_drops_records_and_restores_brief_wait_after_recovery(
    tmp_path: Path,
) -> None:
    path = enable(tmp_path)
    path.parent.mkdir()
    messages: list[str] = []
    handler = logger.add(lambda message: messages.append(str(message)), level="DEBUG")
    try:
        with _stalled_sidecar(path):
            started = time.monotonic()
            for _ in range(50):
                decision_log.record("dropped", {})
            assert time.monotonic() - started < 2.5
            assert not path.exists()
    finally:
        logger.remove(handler)
    assert sum("Decision log write failed" in message for message in messages) == 50

    decision_log.record("after", {})
    (after,) = map(json.loads, path.read_text().splitlines())
    assert after["event"] == "after"

    with _stalled_sidecar(path):
        started = time.monotonic()
        decision_log.record("dropped again", {})
        assert time.monotonic() - started >= 0.08

        enable(tmp_path)
        started = time.monotonic()
        decision_log.record("dropped after reconfigure", {})
        assert time.monotonic() - started >= 0.08
    assert list(map(json.loads, path.read_text().splitlines())) == [after]


def _write_process_records(project, role, rotating, release, started, finished):
    """Pause A at the filesystem rename boundary while B attempts to append."""
    path = enable(project)
    real_replace = Path.replace

    def pause_rotation(source, target):
        if source == path:
            rotating.set()
            if not release.wait(30):
                raise TimeoutError("rotation was not released")
        return real_replace(source, target)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(decision_log, "_max_size_bytes", 16 * 1024)
        patch.setattr(decision_log, "_LOCK_TIMEOUT_S", 30)
        if role == "A":
            patch.setattr(Path, "replace", pause_rotation)
        started.set()
        for index in range(5):
            decision_log.record("search", {"writer": role, "index": index})
        finished.set()


def test_process_writers_retain_generation_and_every_record(tmp_path):
    path = enable(tmp_path)
    path.parent.mkdir()
    old_records = [{"old": index, "padding": "x" * 4096} for index in range(5)]
    path.write_text("".join(json.dumps(item) + "\n" for item in old_records))
    # Both writers' new records fit in one generation. Exactly one rotation is
    # needed, even when the second writer arrives during the first rotation.
    context = multiprocessing.get_context("spawn")
    rotating, release = context.Event(), context.Event()
    started = [context.Event(), context.Event()]
    finished = [context.Event(), context.Event()]
    processes = [
        context.Process(
            target=_write_process_records,
            args=(tmp_path, role, rotating, release, started[i], finished[i]),
        )
        for i, role in enumerate(("A", "B"))
    ]
    running = []
    try:
        processes[0].start()
        running.append(processes[0])
        assert rotating.wait(30), "first writer did not reach rotation"
        processes[1].start()
        running.append(processes[1])
        assert started[1].wait(30), "second writer did not start"
        # B must wait for A's check/rotate/append transaction, not rotate the
        # same generation itself. No sleeps or long subprocess timeouts.
        assert not finished[1].wait(0.2), (
            "second writer finished while rotation was locked"
        )
        release.set()
        for process in processes:
            process.join(30)
            assert process.exitcode == 0
        assert all(event.is_set() for event in finished)
    finally:
        release.set()
        for process in running:
            if process.is_alive():
                process.terminate()
            process.join(1)

    backup = path.with_name(path.name + ".1")
    assert [json.loads(line) for line in backup.read_text().splitlines()] == old_records
    records = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(records) == 10
    assert {(item["writer"], item["index"]) for item in records} == {
        (role, index) for role in ("A", "B") for index in range(5)
    }


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
@pytest.mark.parametrize("nested", [False, True])
def test_new_logs_and_directories_are_owner_only_under_umask_022(tmp_path, nested):
    path = tmp_path / ".chunkhound" / "logs" / "nested" / "private.jsonl"
    if nested:
        enable(tmp_path, path=path)
    else:
        path = enable(tmp_path)
    old_umask = os.umask(0o022)
    try:
        decision_log.record("search", {"query": "private query"})
    finally:
        os.umask(old_umask)
    assert json.loads(path.read_text())["query"] == "private query"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.with_name(path.name + ".lock").stat().st_mode) == 0o600
    for directory in path.parents:
        if directory == tmp_path:
            break
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_existing_log_and_directory_permissions_are_not_changed(tmp_path):
    path = enable(tmp_path)
    path.parent.mkdir()
    path.touch()
    path.parent.chmod(0o750)
    path.chmod(0o640)
    decision_log.record("search", {})
    assert json.loads(path.read_text())["event"] == "search"
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o750


@pytest.mark.skipif(os.name != "posix", reason="POSIX no-follow protection")
def test_symlinked_lock_cannot_create_file_outside_log_directory(tmp_path):
    path = enable(tmp_path)
    assert decision_log.is_enabled()
    path.parent.mkdir()
    outside = tmp_path / "outside"
    lock_path = path.with_name(path.name + ".lock")
    lock_path.symlink_to(outside)

    decision_log.record("search", {"query": "private query"})

    assert not outside.exists()
    assert not path.exists()
    assert lock_path.is_symlink()


@pytest.mark.skipif(os.name != "posix", reason="POSIX no-follow protection")
def test_symlinked_log_cannot_modify_outside_file(tmp_path, capsys):
    path = enable(tmp_path)
    assert decision_log.is_enabled()
    path.parent.mkdir()
    outside = tmp_path / "outside"
    original = b"existing outside content\x00\xff\n"
    outside.write_bytes(original)
    path.symlink_to(outside)

    decision_log.record("search", {"query": "private query"})

    assert outside.read_bytes() == original
    assert path.is_symlink()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


@pytest.mark.parametrize("failure", ["lock", "append", "rotation"])
def test_io_failures_are_debug_logged_and_later_records_still_work(tmp_path, failure):
    path = enable(tmp_path)
    decision_log.record("before", {})
    real_open = os.open

    def fail_open(target, flags, mode=0o777):
        if (failure == "lock" and str(target).endswith(".lock")) or (
            failure == "append" and Path(target) == path
        ):
            raise OSError("unavailable")
        return real_open(target, flags, mode)

    def fail_rotation(source, target):
        raise OSError("unavailable")

    messages = []
    handler = logger.add(lambda message: messages.append(message), level="DEBUG")
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(os, "open", fail_open)
            if failure == "rotation":
                patch.setattr(decision_log, "_max_size_bytes", 0)
                patch.setattr(Path, "replace", fail_rotation)
            decision_log.record("failed", {})
    finally:
        logger.remove(handler)
    decision_log.record("after", {})
    assert [json.loads(line)["event"] for line in path.read_text().splitlines()] == [
        "before",
        "after",
    ]
    assert any(
        message.record["level"].name == "DEBUG"
        and "Decision log write failed" in str(message)
        for message in messages
    )


def test_nonfinite_scores_are_null_in_strict_json_without_losing_records(tmp_path):
    path = enable(tmp_path)
    payload = {
        "score": float("nan"),
        "chunks": [{"scores": [float("inf"), float("-inf"), 0.5]}],
        "metadata": {"nested": {"score": float("nan")}},
    }
    decision_log.record("rerank", payload)
    decision_log.record("search", {})

    def reject_constant(value):
        raise ValueError(f"non-standard JSON constant: {value}")

    records = [
        json.loads(line, parse_constant=reject_constant)
        for line in path.read_text().splitlines()
    ]
    assert len(records) == 2
    assert records[0]["score"] is None
    assert records[0]["chunks"] == [{"scores": [None, None, 0.5]}]
    assert records[0]["metadata"] == {"nested": {"score": None}}
    assert records[1]["event"] == "search"
    assert payload["chunks"][0]["scores"][0] == float("inf")


@pytest.mark.parametrize("value", [0, 0.5, -1, float("nan"), float("inf")])
def test_max_size_requires_at_least_one_finite_mib(value):
    with pytest.raises(ValidationError):
        DecisionLogConfig(max_size_mb=value)


@pytest.mark.parametrize("layer", ["local_config", "global", "env"])
@pytest.mark.parametrize(
    "path_kind", ["home", "absolute", "parent", "source", "traversal", "prefix"]
)
@pytest.mark.parametrize("target_exists", [False, True])
def test_unsafe_log_path_stays_disabled_without_touching_target(
    tmp_path, monkeypatch, layer, path_kind, target_exists
):
    home = tmp_path / "home"
    home.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    configured_path, target = {
        "home": ("~/.bashrc", home / ".bashrc"),
        "absolute": (str(tmp_path / "outside"), tmp_path / "outside"),
        "parent": ("../x", tmp_path / "x"),
        "source": ("src/main.py", project / "src" / "main.py"),
        "traversal": (".chunkhound/../src/main.py", project / "src" / "main.py"),
        "prefix": (
            ".chunkhound-other/log.jsonl",
            project / ".chunkhound-other/log.jsonl",
        ),
    }[path_kind]
    original = b"# operator content\n" * (64 * 1024)
    if target_exists:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(original)
    settings = {"enabled": True, "path": configured_path, "max_size_mb": 1}
    if layer == "env":
        for key, value in settings.items():
            monkeypatch.setenv(f"CHUNKHOUND_DECISION_LOG__{key.upper()}", str(value))
    else:
        config_file = (
            project / ".chunkhound.json"
            if layer == "local_config"
            else home / ".chunkhound.json"
        )
        config_file.write_text(json.dumps({"decision_log": settings}))
        if layer == "global":
            monkeypatch.setenv("CHUNKHOUND_GLOBAL_CONFIG_FILE", str(config_file))
    config = Config(
        target_dir=project,
        skip_layers={"global", "local_config", "env", "config_file", "cli"} - {layer},
    )
    # Refusing a new configuration must also disable a previously active log.
    enable(project)
    messages = []
    handler = logger.add(lambda message: messages.append(str(message)), level="WARNING")
    try:
        decision_log.configure(config, project)
        decision_log.record("search", {"query": "first"})
        decision_log.record("search", {"query": "second"})
    finally:
        logger.remove(handler)
    assert not decision_log.is_enabled()
    assert len(messages) == 1
    assert "outside" in messages[0] and ".chunkhound" in messages[0]
    assert target.exists() == target_exists
    if target_exists:
        assert target.read_bytes() == original
    assert not target.with_name(target.name + ".1").exists()
    assert not (project / ".chunkhound").exists()


@pytest.mark.parametrize("symlink_kind", ["file", "directory"])
def test_symlink_escape_disables_log_without_touching_target(tmp_path, symlink_kind):
    log_dir = tmp_path / ".chunkhound"
    log_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "victim"
    original = b"x" * (1024 * 1024 + 1)
    target.write_bytes(original)
    link = log_dir / "link"
    try:
        link.symlink_to(
            target if symlink_kind == "file" else outside,
            target_is_directory=symlink_kind == "directory",
        )
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    path = link if symlink_kind == "file" else link / "victim"
    messages = []
    handler = logger.add(lambda message: messages.append(str(message)), level="WARNING")
    try:
        enable(tmp_path, path=path, max_size_mb=1)
        decision_log.record("first", {})
        decision_log.record("second", {})
    finally:
        logger.remove(handler)
    assert not decision_log.is_enabled()
    assert len(messages) == 1
    assert "outside" in messages[0]
    assert target.read_bytes() == original
    assert not target.with_name(target.name + ".1").exists()
    assert not (log_dir / "decisions.jsonl").exists()


def _assert_log_path_refused(
    config: SimpleNamespace,
    project: Path,
    reason: str,
) -> None:
    """Check that refusal clears an active log without creating files."""
    enable(project)
    files_before = set(project.rglob("*"))
    messages: list[str] = []
    handler = logger.add(lambda message: messages.append(str(message)), level="WARNING")
    try:
        decision_log.configure(config, project)
        decision_log.record("first", {})
        decision_log.record("second", {})
    finally:
        logger.remove(handler)
    assert not decision_log.is_enabled()
    assert len(messages) == 1
    assert f"Decision log disabled: {reason}" in messages[0]
    assert set(project.rglob("*")) == files_before


@pytest.mark.parametrize(
    ("database_file", "log_file", "hard_link", "reason"),
    [
        pytest.param(
            "db/chunks.db",
            "db/chunks.db",
            None,
            "resolved path must end in .jsonl",
            id="default-database",
        ),
        pytest.param(
            "db/chunks.db",
            "d.jsonl",
            "d.jsonl",
            "log file conflicts with the database",
            id="hard-linked-log",
        ),
        pytest.param(
            "index.jsonl",
            "index.jsonl",
            None,
            "log file conflicts with the database",
            id="jsonl-database",
        ),
        pytest.param(
            "d.jsonl.1",
            "d.jsonl",
            None,
            "rotation file conflicts with the database",
            id="rotation-file",
        ),
        pytest.param(
            "db/chunks.db",
            "d.jsonl",
            "d.jsonl.1",
            "rotation file conflicts with the database",
            id="hard-linked-rotation",
        ),
        pytest.param(
            "d.jsonl.lock",
            "d.jsonl",
            None,
            "lock file conflicts with the database",
            id="lock-file",
        ),
    ],
)
def test_log_path_conflicts_leave_database_untouched(
    tmp_path: Path,
    database_file: str,
    log_file: str,
    hard_link: str | None,
    reason: str,
) -> None:
    log_dir = tmp_path / ".chunkhound"
    db_path = log_dir / database_file
    db_path.parent.mkdir(parents=True)
    original = b"x" * (1024 * 1024 + 1)
    db_path.write_bytes(original)
    if hard_link is not None:
        try:
            (log_dir / hard_link).hardlink_to(db_path)
        except (OSError, NotImplementedError):
            pytest.skip("hard links unavailable")
    path = log_dir / log_file
    if path.with_name(path.name + ".1").exists():
        path.write_bytes(b"y" * len(original))

    config = SimpleNamespace(
        database=DatabaseConfig(
            path=db_path.parent if database_file == "db/chunks.db" else db_path
        ),
        decision_log=DecisionLogConfig(enabled=True, path=path, max_size_mb=1),
    )
    _assert_log_path_refused(config, tmp_path, reason)
    assert db_path.read_bytes() == original


def test_database_conflict_warns_once_despite_stale_lancedb(tmp_path: Path) -> None:
    log_dir = tmp_path / ".chunkhound"
    (log_dir / "lancedb.lancedb").mkdir(parents=True)
    db_path = log_dir / "index.jsonl"
    original = b"database content"
    db_path.write_bytes(original)
    config = SimpleNamespace(
        database=DatabaseConfig(path=db_path),
        decision_log=DecisionLogConfig(enabled=True, path=db_path),
    )
    _assert_log_path_refused(config, tmp_path, "log file conflicts with the database")
    assert db_path.read_bytes() == original


def test_default_log_writes_despite_leftover_lancedb(tmp_path: Path) -> None:
    log_dir = tmp_path / ".chunkhound"
    db_dir = log_dir / "db"
    (db_dir / "lancedb.lancedb").mkdir(parents=True)
    config = SimpleNamespace(
        database=DatabaseConfig(path=db_dir),
        decision_log=DecisionLogConfig(enabled=True),
    )
    decision_log.configure(config, tmp_path)
    assert decision_log.is_enabled()
    decision_log.record("search", {})
    assert json.loads((log_dir / "decisions.jsonl").read_text())["event"] == "search"
    assert not (db_dir / "chunks.db").exists()


def test_log_cannot_create_file_at_uninitialized_database_path(tmp_path: Path) -> None:
    path = tmp_path / ".chunkhound" / "x.jsonl"
    config = SimpleNamespace(
        database=DatabaseConfig(path=path),
        decision_log=DecisionLogConfig(enabled=True, path=path),
    )
    _assert_log_path_refused(config, tmp_path, "log file conflicts with the database")


@pytest.mark.parametrize("via_symlink", [False, True])
def test_log_refuses_resolved_filename_without_jsonl(
    tmp_path: Path, via_symlink: bool
) -> None:
    log_dir = tmp_path / ".chunkhound"
    path = log_dir / "daemon.log"
    if via_symlink:
        log_dir.mkdir()
        link = log_dir / "alias.jsonl"
        try:
            link.symlink_to(path)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks unavailable")
        path = link
    config = SimpleNamespace(
        database=DatabaseConfig(path=log_dir / "db"),
        decision_log=DecisionLogConfig(enabled=True, path=path),
    )
    _assert_log_path_refused(config, tmp_path, "resolved path must end in .jsonl")


@pytest.mark.parametrize("log_file", [None, ".chunkhound/db/custom.jsonl"])
def test_log_can_share_database_directory(tmp_path: Path, log_file: str | None) -> None:
    db_path = tmp_path / ".chunkhound" / "db" / "chunks.db"
    db_path.parent.mkdir(parents=True)
    original = b"database content"
    db_path.write_bytes(original)
    config = SimpleNamespace(
        database=DatabaseConfig(path=db_path.parent),
        decision_log=DecisionLogConfig(
            enabled=True, path=Path(log_file) if log_file is not None else None
        ),
    )
    decision_log.configure(config, tmp_path)
    assert decision_log.is_enabled()
    decision_log.record("search", {})
    path = tmp_path / (log_file or ".chunkhound/decisions.jsonl")
    assert json.loads(path.read_text())["event"] == "search"
    assert db_path.read_bytes() == original


def test_log_directory_itself_is_resolved_for_containment(tmp_path):
    storage = tmp_path / "storage"
    storage.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    try:
        (project / ".chunkhound").symlink_to(storage, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    db_dir = project / ".chunkhound" / "db"
    db_dir.mkdir()
    db_path = db_dir / "chunks.db"
    original = b"database content"
    db_path.write_bytes(original)
    config = SimpleNamespace(
        database=DatabaseConfig(path=db_dir),
        decision_log=DecisionLogConfig(
            enabled=True, path=Path(".chunkhound/logs/../custom.jsonl")
        ),
    )
    decision_log.configure(config, project)
    assert decision_log.is_enabled()
    decision_log.record("search", {})
    assert json.loads((storage / "custom.jsonl").read_text())["event"] == "search"
    assert db_path.read_bytes() == original


def test_environment_enables_log_through_config(tmp_path, monkeypatch):
    monkeypatch.setenv("CHUNKHOUND_DECISION_LOG__ENABLED", "true")
    monkeypatch.setenv("CHUNKHOUND_DECISION_LOG__PATH", ".chunkhound/logs/custom.jsonl")
    monkeypatch.setenv("CHUNKHOUND_DECISION_LOG__MAX_SIZE_MB", "2")
    config = Config(
        target_dir=tmp_path,
        skip_layers={"global", "local_config", "config_file", "cli"},
    )
    assert config.decision_log.enabled
    assert config.decision_log.max_size_mb == 2
    decision_log.configure(config, tmp_path)
    decision_log.record("env", {})
    path = tmp_path / ".chunkhound/logs/custom.jsonl"
    assert json.loads(path.read_text())["event"] == "env"


def test_file_config_overrides_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("CHUNKHOUND_DECISION_LOG__ENABLED", "true")
    (tmp_path / ".chunkhound.json").write_text(
        json.dumps({"decision_log": {"enabled": False, "max_size_mb": 3}})
    )
    config = Config(target_dir=tmp_path, skip_layers={"global", "config_file", "cli"})
    assert not config.decision_log.enabled
    assert config.decision_log.max_size_mb == 3
    decision_log.configure(config, tmp_path)
    decision_log.record("disabled", {})
    assert not (tmp_path / ".chunkhound").exists()
