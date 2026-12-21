from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from threading import Event, Lock, Thread
from typing import Any

from .database import SQLiteStore
from .scheduler import BackgroundDeferred, ResourceScheduler


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True, slots=True)
class TaskStepResult:
    checkpoint: dict[str, Any]
    complete: bool


TaskHandler = Callable[[dict[str, Any], Event], TaskStepResult]


class TaskRunner:
    """Single background worker; only explicitly registered local task types run."""

    def __init__(
        self,
        store: SQLiteStore,
        scheduler: ResourceScheduler,
        *,
        handlers: dict[str, TaskHandler] | None = None,
        poll_interval_seconds: float = 1.0,
    ) -> None:
        self.store = store
        self.scheduler = scheduler
        self._handlers = handlers or {
            "maintenance.rebuild_knowledge_index": self._rebuild_knowledge_index,
        }
        self._poll_interval = max(0.1, poll_interval_seconds)
        self._stop_event = Event()
        self._thread: Thread | None = None
        self._stats_lock = Lock()
        self._last_step_at: str | None = None
        self._last_step_result: str | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = Thread(target=self._run, name="aic-background-worker", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 10.0) -> None:
        self._stop_event.set()
        self.scheduler.interrupt_background()
        if self._thread is not None:
            self._thread.join(timeout=max(0.0, timeout))

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._stop_event.is_set()

    @property
    def registered_task_types(self) -> tuple[str, ...]:
        return tuple(sorted(self._handlers))

    def snapshot(self) -> dict[str, Any]:
        with self._stats_lock:
            return {
                "worker_running": self.is_running,
                "registered_task_types": list(self._handlers),
                "last_step_at": self._last_step_at,
                "last_step_result": self._last_step_result,
            }

    def run_once(self) -> bool:
        """Claim and run no more than one registered task; useful for deterministic tests."""
        if self._stop_event.is_set() or not self._handlers or not self.scheduler.background_available:
            return False
        task = self.store.claim_next_task(set(self._handlers))
        if task is None:
            return False
        if self._stop_event.is_set():
            self.store.set_task_status(task["id"], "defer")
            return False
        handler = self._handlers[task["task_type"]]

        def run_handler(interrupt: Event) -> str:
            if self._stop_event.is_set():
                interrupt.set()
            try:
                result = handler(task, interrupt)
                if not isinstance(result, TaskStepResult):
                    raise TypeError("Task handler returned an invalid step result.")
                updated = self.store.finish_task_step(
                    task["id"], result.checkpoint, complete=result.complete
                )
                if updated is None:
                    return "task_state_changed"
                return "completed" if result.complete else "checkpointed_and_deferred"
            except Exception:
                try:
                    failed = self.store.fail_task_step(task["id"])
                except Exception:
                    return "failed_unrecorded"
                return "failed" if failed is not None else "task_state_changed"

        try:
            outcome = self.scheduler.run_background(run_handler)
        except BackgroundDeferred:
            try:
                self.store.set_task_status(task["id"], "defer")
                outcome = "deferred_for_interactive_work"
            except Exception:
                outcome = "failed_unrecorded"
        except Exception:
            try:
                failed = self.store.fail_task_step(task["id"])
            except Exception:
                outcome = "failed_unrecorded"
            else:
                outcome = "failed" if failed is not None else "task_state_changed"
        with self._stats_lock:
            self._last_step_at = _utc_now()
            self._last_step_result = outcome
        return True

    def _run(self) -> None:
        while not self._stop_event.is_set():
            if self.run_once():
                continue
            self._stop_event.wait(self._poll_interval)

    def _rebuild_knowledge_index(self, task: dict[str, Any], interrupt: Event) -> TaskStepResult:
        checkpoint = task.get("checkpoint") or {}
        if interrupt.is_set():
            return TaskStepResult(checkpoint=checkpoint, complete=False)
        indexed_entries = self.store.rebuild_knowledge_index()
        return TaskStepResult(
            checkpoint={"phase": "complete", "indexed_entries": indexed_entries},
            complete=True,
        )
