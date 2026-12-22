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
from typing import Any

from .database import SQLiteStore
from .task_policy import Decision

logger = logging.getLogger(__name__)

# Only internal, level-1 handlers exist. Anything else is held, not executed.
EXECUTABLE_KINDS: frozenset[str] = frozenset({"draft.write_internal", "journal.write", "memory.propose"})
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
