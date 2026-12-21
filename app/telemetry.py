from __future__ import annotations

from datetime import datetime, timezone
from threading import Lock
from time import perf_counter
from typing import Any


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class RuntimeTelemetry:
    """In-memory, content-free counters for the local status dashboard."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._started_at = _utc_now()
        self._active = 0
        self._total = 0
        self._failures = 0
        self._last_activity_at: str | None = None
        self._last_duration_ms: int | None = None
        self._last_result: str | None = None

    def begin_model_call(self) -> float:
        with self._lock:
            self._active += 1
            self._total += 1
        return perf_counter()

    def finish_model_call(self, started: float, succeeded: bool) -> None:
        duration_ms = round((perf_counter() - started) * 1000)
        with self._lock:
            self._active = max(0, self._active - 1)
            if not succeeded:
                self._failures += 1
            self._last_activity_at = _utc_now()
            self._last_duration_ms = duration_ms
            self._last_result = "succeeded" if succeeded else "failed"

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "process_started_at": self._started_at,
                "model_calls_total": self._total,
                "model_calls_failed": self._failures,
                "model_calls_in_flight": self._active,
                "last_model_call_at": self._last_activity_at,
                "last_model_duration_ms": self._last_duration_ms,
                "last_model_result": self._last_result,
            }
