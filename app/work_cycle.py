"""Level-1 work cycle for owner-approved work items.

One tick claims a bounded number of pending steps, passes each one through the
single policy gate (`SQLiteStore.authorize_step`), executes only the internal
handlers registered here, and records every decision in the local journal.
The journal stores action kinds and titles, never draft text.

The cycle is disabled by default. Owner-triggered ticks and the kill switch are
the only entry points; there is no background loop in this stage.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Callable

from .database import SQLiteStore
from .task_policy import EXECUTABLE_KINDS, Decision

logger = logging.getLogger(__name__)

MAX_TICK_STEPS = 5

_DRAFT_SYSTEM_PROMPT = (
    "Ты помогаешь владельцу готовить внутренние черновики. Пиши кратко, по-русски, "
    "без выдуманных фактов и без обращений к внешним сервисам."
)


class WorkCycle:
    def __init__(self, store: SQLiteStore, model: Any) -> None:
        self.store = store
        self.model = model

    def tick(self, max_steps: int = 1) -> dict[str, Any]:
        if not self.store.work_cycle_enabled():
            return {"status": "disabled", "executed": 0, "held": 0, "steps": []}
        max_steps = max(1, min(int(max_steps), MAX_TICK_STEPS))
        executed: list[dict[str, str]] = []
        held = 0
        skipped: set[str] = set()
        for _ in range(max_steps):
            candidate = self.store.next_pending_step(EXECUTABLE_KINDS, skipped)
            if candidate is None:
                break
            step_id = candidate["step_id"]
            kind = candidate["action_kind"]
            skipped.add(step_id)  # each step is considered at most once per tick

            if kind not in EXECUTABLE_KINDS:
                # Self-change kinds: the gate records a proposal and never executes.
                decision = self.store.authorize_step(candidate["work_item_id"], step_id) or {}
                self._journal("work_step_held", f"{kind}: {decision.get('decision', 'unknown')}")
                held += 1
                continue

            decision = self.store.authorize_step(candidate["work_item_id"], step_id) or {}
            if decision.get("decision") != Decision.ALLOW.value:
                self._journal("work_step_held", f"{kind}: {decision.get('decision', 'unknown')}")
                held += 1
                continue

            try:
                output = self._execute(candidate)
            except Exception:  # noqa: BLE001 - keep the cycle alive; the detail stays out of the journal
                logger.warning("Work step %s failed during execution.", step_id)
                self.store.block_step(step_id)
                self._journal("work_step_failed", f"{kind}: execution failed")
                held += 1
                continue

            self.store.record_step_result(step_id, output)
            self._journal("work_step_done", f"{kind}: {candidate['step_title']}")
            executed.append({"step_id": step_id, "action_kind": kind})

        return {"status": "ran", "executed": len(executed), "held": held, "steps": executed}

    def _execute(self, candidate: dict[str, Any]) -> str:
        kind = candidate["action_kind"]
        title = candidate["step_title"]
        if kind == "draft.write_internal":
            messages = [
                {"role": "system", "content": _DRAFT_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": (
                        f"Задача: {candidate['item_title']}\n"
                        f"Цель: {candidate['goal']}\n"
                        f"Шаг: {title}\n"
                        "Подготовь черновик этого шага."
                    ),
                },
            ]
            return str(self.model.chat(messages)).strip()
        if kind == "journal.write":
            return title
        if kind == "memory.propose":
            # Proposal only: unverified candidates are not written to curated memory.
            return f"Кандидат памяти (не подтверждён): {title}"
        raise ValueError("No handler for this action kind.")

    def _journal(self, event_type: str, summary: str) -> None:
        self.store.add_journal_entry(event_type, summary)


class WorkCycleRunner:
    """Background ticker. It only ticks while the cycle is enabled and never competes with interactive work."""

    def __init__(
        self,
        cycle: WorkCycle,
        interval_seconds: int,
        is_busy: Callable[[], bool] | None = None,
    ) -> None:
        self.cycle = cycle
        # Lower bound is enforced in Settings (AIC_WORK_CYCLE_INTERVAL_SECONDS, 5-3600).
        self.interval_seconds = float(interval_seconds)
        self._is_busy = is_busy or (lambda: False)
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.is_running:
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="aic-work-cycle", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 10.0) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
        self._thread = None

    def _loop(self) -> None:
        while not self._stop_event.wait(self.interval_seconds):
            if self._is_busy():
                continue
            try:
                self.cycle.tick(1)
            except Exception:  # noqa: BLE001 - the runner must survive a failed tick
                logger.warning("Work cycle tick failed; it will retry on the next interval.")
