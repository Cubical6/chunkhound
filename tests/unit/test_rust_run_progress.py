"""Protect the ordering of concurrent native progress callbacks."""

from __future__ import annotations

from threading import Event, Thread

import pytest

from chunkhound.providers.database import rust_run_progress


def test_concurrent_callbacks_keep_the_latest_phase_and_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timeout = 5
    first_time = "2026-12-25T16:20:00.000001"
    second_time = "2026-12-25T16:20:00.000002"
    sampled = Event()
    release = Event()

    class PausingDatetime:
        """Pause the first callback after it has sampled its timestamp."""

        @classmethod
        def now(cls) -> PausingDatetime:
            """Return a clock sample that can pause when formatted."""
            return cls()

        def isoformat(self) -> str:
            """Gate the older timestamp while the second callback starts."""
            if sampled.is_set():
                return second_time
            sampled.set()
            assert release.wait(timeout=timeout), "timestamp gate was not released"
            return first_time

    monkeypatch.setattr(rust_run_progress, "datetime", PausingDatetime)
    progress = rust_run_progress.RustRunProgress()
    first = Thread(target=progress.note, args=("write-prepare", 0, 0, 0), daemon=True)
    second = Thread(target=progress.note, args=("embed", 3, 10, 0), daemon=True)

    first.start()
    try:
        assert sampled.wait(timeout=timeout), "first callback did not sample the clock"
        second.start()
        # Without the lock, the second callback publishes before the first resumes.
        second.join(timeout=0.5)
    finally:
        release.set()
        first.join(timeout=timeout)
        if second.ident is not None:
            second.join(timeout=timeout)

    assert not first.is_alive()
    assert not second.is_alive()
    status = progress.snapshot()
    assert status["phase"] == "embed"
    assert status["last_progress_at"] == second_time
    assert status["phases"]["embed"]["completed"] == 3
