"""Track the latest user-visible progress of a native indexing run."""

from datetime import datetime
from threading import Lock
from typing import Any

_PHASE_UNITS = {
    "diff": "files",
    "parse": "files",
    "embed": "chunks",
    "write-data": "batches",
}


class RustRunProgress:
    """Keep bounded progress and serialize recording with status reads."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._latest: tuple[str | None, str | None] = (None, None)
        self._phases: dict[str, dict[str, int | str | bool | None]] = {}

    def note(self, phase: str, current: int, total: int, chunks: int) -> None:
        """Record a callback without retaining progress history."""
        with self._lock:
            reported_at = datetime.now().isoformat()
            unit = _PHASE_UNITS.get(phase)
            if unit is not None:
                entry: dict[str, int | str | bool | None] = {
                    "completed": current,
                    "total": total or None,
                    "unit": unit,
                    "total_is_estimate": phase == "embed",
                }
                if phase == "write-data":
                    # Batches count when prepared; chunks count only after commit.
                    entry["chunks_committed"] = chunks
                self._phases[phase] = entry
            self._latest = (phase, reported_at)

    def snapshot(self) -> dict[str, Any]:
        """Return a detached snapshot suitable for a status response."""
        with self._lock:
            phase, reported_at = self._latest
            return {
                "phase": phase,
                "last_progress_at": reported_at,
                "phases": {name: entry.copy() for name, entry in self._phases.items()},
            }
