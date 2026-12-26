"""Keep and log the latest database compaction outcomes."""

import os
import threading
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, TypedDict

from loguru import logger

CompactionOutcome = Literal["completed", "failed", "skipped"]
CompactionRunner = Literal["python", "rust"]


class CompactionEvent(TypedDict):
    """Describe a terminal compaction outcome using JSON values."""

    outcome: CompactionOutcome
    runner: CompactionRunner
    reason: str | None
    size_before: int | None
    size_after: int | None
    timestamp: str


class CompactionStatus(TypedDict):
    """Report recent compaction history without losing the latest failure."""

    last: CompactionEvent | None
    last_failure: CompactionEvent | None


def compaction_file_size(path: Path | str) -> int | None:
    """Read the size for reporting even if the file is temporarily absent."""
    if str(path) == ":memory:":
        return None
    try:
        return os.path.getsize(path)
    except OSError:
        return None


def _completed_sizes(size_before: int | None, size_after: int | None) -> str:
    """Describe the available sizes and the reduction when it can be calculated."""
    before = f"{size_before:,}" if size_before is not None else "unknown"
    after = f"{size_after:,}" if size_after is not None else "unknown"
    sizes = f"{before} → {after} bytes"
    if size_before is None or size_after is None:
        return sizes
    reduction = (1.0 - size_after / size_before) * 100.0 if size_before else 0.0
    return f"{sizes} ({reduction:.1f}% reduction)"


class CompactionOutcomes:
    """Publish compaction outcomes independently of the database executor."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last: CompactionEvent | None = None
        self._last_failure: CompactionEvent | None = None

    def record(
        self,
        outcome: CompactionOutcome,
        runner: CompactionRunner,
        *,
        reason: str | Exception | None = None,
        size_before: int | None = None,
        size_after: int | None = None,
    ) -> None:
        """Publish an outcome without letting reporting errors affect database work."""
        with suppress(Exception):
            explanation = str(reason) if reason is not None else None
            if isinstance(reason, Exception) and not explanation:
                explanation = type(reason).__name__
            with self._lock:
                previous = self._last
                repeated_skip = (
                    outcome == "skipped"
                    and previous is not None
                    and previous["outcome"] == outcome
                    and previous["runner"] == runner
                    and previous["reason"] == explanation
                )
                event = CompactionEvent(
                    outcome=outcome,
                    runner=runner,
                    reason=explanation,
                    size_before=size_before,
                    size_after=size_after,
                    timestamp=datetime.now(UTC).isoformat(),
                )
                self._last = event
                if outcome == "failed":
                    self._last_failure = event

            if repeated_skip:
                return
            log = logger.bind(compaction_outcome=True)
            if outcome == "failed":
                log.error("Compaction failed ({}): {}", runner, explanation)
            elif outcome == "skipped":
                log.info("Compaction skipped ({}): {}", runner, explanation)
            else:
                log.info(
                    "Compaction complete: {} ({})",
                    _completed_sizes(size_before, size_after),
                    runner,
                )

    def snapshot(self) -> CompactionStatus:
        """Return a detached snapshot without opening or waiting for the database."""
        with self._lock:
            return {
                "last": self._last.copy() if self._last is not None else None,
                "last_failure": (
                    self._last_failure.copy()
                    if self._last_failure is not None
                    else None
                ),
            }
