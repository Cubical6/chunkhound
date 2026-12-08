from __future__ import annotations

import argparse
import contextlib
import os
import stat
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from chunkhound.daemon.discovery import DaemonDiscovery


def _set_runtime_dir_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Isolate daemon runtime metadata and user-scoped registry state."""
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CHUNKHOUND_DAEMON_RUNTIME_DIR", str(runtime_dir))
    registry_dir = tmp_path / "registry"
    registry_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CHUNKHOUND_DAEMON_REGISTRY_DIR", str(registry_dir))


def test_daemon_spawns_keep_three_previous_logs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_runtime_dir_env(monkeypatch, tmp_path)
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    discovery = DaemonDiscovery(project_dir)
    log_path = discovery.get_daemon_log_path()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    args = argparse.Namespace(command="_daemon", verbose=False, debug=False)
    with patch.object(subprocess, "Popen") as popen:
        for attempt in range(1, 5):
            log_path.write_text(f"daemon output {attempt}", encoding="utf-8")
            discovery._start_daemon_subprocess(args, socket_path="tcp:127.0.0.1:54999")
            assert log_path.read_text(encoding="utf-8") == ""

    assert popen.call_count == 4
    for index in range(1, 4):
        backup = log_path.with_name(f"daemon.log.{index}")
        assert backup.read_text(encoding="utf-8") == f"daemon output {5 - index}"
    assert not log_path.with_name("daemon.log.4").exists()


def test_daemon_spawns_without_previous_output_create_no_backup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_runtime_dir_env(monkeypatch, tmp_path)
    args = argparse.Namespace(command="_daemon", verbose=False, debug=False)
    for empty_log in (False, True):
        project_dir = tmp_path / ("empty" if empty_log else "fresh")
        project_dir.mkdir()
        discovery = DaemonDiscovery(project_dir)
        log_path = discovery.get_daemon_log_path()
        if empty_log:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.write_text("", encoding="utf-8")

        with patch.object(subprocess, "Popen") as popen:
            discovery._start_daemon_subprocess(args, socket_path="tcp:127.0.0.1:54999")

        popen.assert_called_once()
        assert log_path.read_text(encoding="utf-8") == ""
        assert not list(log_path.parent.glob("daemon.log.*"))


@pytest.mark.parametrize("final_replace_fails", [False, True])
def test_daemon_spawn_succeeds_when_log_rotation_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, final_replace_fails: bool
) -> None:
    _set_runtime_dir_env(monkeypatch, tmp_path)
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    discovery = DaemonDiscovery(project_dir)
    log_path = discovery.get_daemon_log_path()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text("previous daemon output", encoding="utf-8")
    for index in range(1, 4):
        log_path.with_name(f"daemon.log.{index}").write_text(
            f"backup {index}", encoding="utf-8"
        )
    original_replace = Path.replace

    def replace_with_failed_shift(source: Path, target: Path) -> Path:
        if final_replace_fails or source.name in (
            "daemon.log.1",
            "daemon.log.2",
            "daemon.log.3",
        ):
            raise OSError("file in use")
        return original_replace(source, target)

    args = argparse.Namespace(command="_daemon", verbose=False, debug=False)
    with (
        patch.object(Path, "replace", replace_with_failed_shift),
        patch.object(subprocess, "Popen") as popen,
    ):
        discovery._start_daemon_subprocess(args, socket_path="tcp:127.0.0.1:54999")

    popen.assert_called_once()
    assert log_path.read_text(encoding="utf-8") == ""
    expected = "backup 1" if final_replace_fails else "previous daemon output"
    assert log_path.with_name("daemon.log.1").read_text(encoding="utf-8") == expected
    for index in range(2, 4):
        backup = log_path.with_name(f"daemon.log.{index}")
        assert backup.read_text(encoding="utf-8") == f"backup {index}"
    assert not list(log_path.parent.glob("daemon.log.*.rotating"))


def test_daemon_startup_failure_describes_only_current_attempt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_runtime_dir_env(monkeypatch, tmp_path)
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    discovery = DaemonDiscovery(project_dir)
    log_path = discovery.get_daemon_log_path()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(
        f"[{datetime.now().isoformat()}] [startup] startup: startup completed "
        "duration=4.153s\n",
        encoding="utf-8",
    )
    args = argparse.Namespace(command="_daemon", verbose=False, debug=False)
    with patch.object(subprocess, "Popen"):
        discovery._start_daemon_subprocess(args, socket_path="tcp:127.0.0.1:54999")

    message = discovery.format_startup_failure(
        prefix="ChunkHound daemon did not start within 30.0s",
        log_path=log_path,
    )
    assert "Daemon log was empty or unavailable" in message
    assert "Daemon startup status: completed" not in message


@pytest.mark.skipif(sys.platform == "win32", reason="Requires POSIX file modes")
def test_daemon_spawn_preserves_log_mode_and_inode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_runtime_dir_env(monkeypatch, tmp_path)
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    discovery = DaemonDiscovery(project_dir)
    log_path = discovery.get_daemon_log_path()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text("previous daemon output", encoding="utf-8")
    log_path.chmod(0o640)
    inode = log_path.stat().st_ino
    args = argparse.Namespace(command="_daemon", verbose=False, debug=False)
    with patch.object(subprocess, "Popen"):
        discovery._start_daemon_subprocess(args, socket_path="tcp:127.0.0.1:54999")

    assert log_path.read_text(encoding="utf-8") == ""
    assert stat.S_IMODE(log_path.stat().st_mode) == 0o640
    assert log_path.stat().st_ino == inode
    backup = log_path.with_name("daemon.log.1")
    assert backup.read_text(encoding="utf-8") == "previous daemon output"
    assert stat.S_IMODE(backup.stat().st_mode) == 0o640


@pytest.mark.skipif(sys.platform == "win32", reason="Requires POSIX file modes")
def test_daemon_spawn_keeps_log_mode_when_metadata_copy_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_runtime_dir_env(monkeypatch, tmp_path)
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    discovery = DaemonDiscovery(project_dir)
    log_path = discovery.get_daemon_log_path()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text("previous daemon output", encoding="utf-8")
    log_path.chmod(0o640)
    args = argparse.Namespace(command="_daemon", verbose=False, debug=False)
    with (
        patch(
            "chunkhound.daemon.log_rotation.shutil.copystat",
            side_effect=OSError("metadata unavailable"),
        ),
        patch.object(subprocess, "Popen"),
    ):
        discovery._start_daemon_subprocess(args, socket_path="tcp:127.0.0.1:54999")

    backup = log_path.with_name("daemon.log.1")
    assert backup.read_text(encoding="utf-8") == "previous daemon output"
    assert stat.S_IMODE(backup.stat().st_mode) == 0o640


@pytest.mark.skipif(not hasattr(os, "chflags"), reason="Requires BSD file flags")
def test_daemon_spawn_does_not_rotate_an_append_only_log(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_runtime_dir_env(monkeypatch, tmp_path)
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    discovery = DaemonDiscovery(project_dir)
    log_path = discovery.get_daemon_log_path()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text("previous daemon output", encoding="utf-8")
    args = argparse.Namespace(command="_daemon", verbose=False, debug=False)
    os.chflags(log_path, stat.UF_APPEND)
    try:
        with patch.object(subprocess, "Popen"), pytest.raises(PermissionError):
            discovery._start_daemon_subprocess(args, socket_path="tcp:127.0.0.1:54999")

        assert not log_path.with_name("daemon.log.1").exists()
        assert list(log_path.parent.glob("daemon.log.*.rotating")) == []
    finally:
        for p in log_path.parent.glob("daemon.log*"):
            with contextlib.suppress(OSError):
                os.chflags(p, 0)


@pytest.mark.parametrize(
    "clear_behavior",
    [
        pytest.param(
            "clears",
            marks=pytest.mark.skipif(
                sys.version_info < (3, 11),
                reason="Before 3.11, pathlib binds os.stat/os.replace at import time",
            ),
        ),
        "raises",
        "ignored",
    ],
)
def test_daemon_spawn_never_leaves_a_no_unlink_backup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clear_behavior: str
) -> None:
    _set_runtime_dir_env(monkeypatch, tmp_path)
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    discovery = DaemonDiscovery(project_dir)
    log_path = discovery.get_daemon_log_path()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text("previous daemon output", encoding="utf-8")
    for index, content in enumerate(("one", "two", "three"), start=1):
        log_path.with_name(f"daemon.log.{index}").write_text(content, encoding="utf-8")

    log_dir = str(log_path.parent.resolve())
    nounlink_flags = stat.UF_NOUNLINK | stat.SF_NOUNLINK
    flags_by_path = {str(log_path.resolve()): stat.UF_NOUNLINK | stat.UF_NODUMP}
    real_stat = os.stat
    real_replace = os.replace

    class StatWithFlags:
        def __init__(self, result: os.stat_result, flags: int) -> None:
            self.result = result
            self.st_flags = flags

        def __getattr__(self, name: str) -> Any:
            return getattr(self.result, name)

        def __getitem__(self, index: int) -> Any:
            return self.result[index]

    def path_key(path: Any) -> str:
        return os.path.realpath(os.fsdecode(path))

    def fake_stat(path: Any, *args: Any, **kwargs: Any) -> Any:
        result = real_stat(path, *args, **kwargs)
        if isinstance(path, int):
            return result
        key = path_key(path)
        if os.path.dirname(key) != log_dir:
            return result
        return StatWithFlags(
            result, flags_by_path.get(key, getattr(result, "st_flags", 0))
        )

    def fake_chflags(path: Any, flags: int, *, follow_symlinks: bool = True) -> None:
        key = path_key(path)
        if (
            Path(key).match("daemon.log.*.rotating")
            and flags_by_path.get(key, 0) & nounlink_flags
            and not flags & nounlink_flags
        ):
            if clear_behavior == "raises":
                raise PermissionError("Cannot clear NOUNLINK")
            if clear_behavior == "ignored":
                return
        flags_by_path[key] = flags

    def fake_replace(source: Any, target: Any, **kwargs: Any) -> None:
        # File flags follow the file across a rename, not the old path.
        source_key, target_key = path_key(source), path_key(target)
        real_replace(source, target, **kwargs)
        if os.path.dirname(source_key) == log_dir:
            flags_by_path.pop(target_key, None)
            if source_key in flags_by_path:
                flags_by_path[target_key] = flags_by_path.pop(source_key)

    # Keep real copystat: it reads st_flags and copies them via fake_chflags.
    monkeypatch.setattr(os, "stat", fake_stat)
    monkeypatch.setattr(os, "chflags", fake_chflags, raising=False)
    monkeypatch.setattr(os, "replace", fake_replace)
    args = argparse.Namespace(command="_daemon", verbose=False, debug=False)
    with patch.object(subprocess, "Popen") as popen:
        discovery._start_daemon_subprocess(args, socket_path="tcp:127.0.0.1:54999")

    popen.assert_called_once()
    assert log_path.read_text(encoding="utf-8") == ""
    if clear_behavior == "clears":
        expected = ("previous daemon output", "one", "two")
        backup_flags = getattr(log_path.with_name("daemon.log.1").stat(), "st_flags", 0)
        assert not backup_flags & nounlink_flags
        assert backup_flags & stat.UF_NODUMP
    else:
        expected = ("one", "two", "three")
    for index, content in enumerate(expected, start=1):
        assert (
            log_path.with_name(f"daemon.log.{index}").read_text(encoding="utf-8")
            == content
        )
    # In raises/ignored, fake chflags never sets NOUNLINK on the real temp file,
    # so this checks that finally removes the temp after the early return.
    # On real BSD the temp keeps NOUNLINK and stays behind (accepted design).
    assert not list(log_path.parent.glob("daemon.log.*.rotating"))


@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="Root ignores mode bits"
)
def test_daemon_spawn_does_not_rotate_a_read_only_log(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_runtime_dir_env(monkeypatch, tmp_path)
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    discovery = DaemonDiscovery(project_dir)
    log_path = discovery.get_daemon_log_path()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text("previous daemon output", encoding="utf-8")
    args = argparse.Namespace(command="_daemon", verbose=False, debug=False)
    os.chmod(log_path, 0o444)
    try:
        if os.access(log_path, os.W_OK):
            pytest.skip("Process can still write a read-only file")
        with patch.object(subprocess, "Popen"), pytest.raises(PermissionError):
            discovery._start_daemon_subprocess(args, socket_path="tcp:127.0.0.1:54999")

        assert not log_path.with_name("daemon.log.1").exists()
        assert list(log_path.parent.glob("daemon.log.*.rotating")) == []
    finally:
        for p in log_path.parent.glob("daemon.log*"):
            with contextlib.suppress(OSError):
                os.chmod(p, 0o644)


@pytest.mark.skipif(sys.platform == "win32", reason="Symlinks require privileges")
def test_daemon_spawn_preserves_log_symlink(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_runtime_dir_env(monkeypatch, tmp_path)
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    discovery = DaemonDiscovery(project_dir)
    log_path = discovery.get_daemon_log_path()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    target = tmp_path / "external.log"
    target.write_text("previous daemon output", encoding="utf-8")
    log_path.symlink_to(target)
    args = argparse.Namespace(command="_daemon", verbose=False, debug=False)
    with patch.object(subprocess, "Popen"):
        discovery._start_daemon_subprocess(args, socket_path="tcp:127.0.0.1:54999")

    assert log_path.is_symlink()
    assert log_path.resolve() == target.resolve()
    assert target.read_text(encoding="utf-8") == ""
    backup = log_path.with_name("daemon.log.1")
    assert backup.read_text(encoding="utf-8") == "previous daemon output"
