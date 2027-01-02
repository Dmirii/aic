"""Stage 2, step 1: a `/goal` without a template becomes a loop-mode task the owner approves, then the loop runs it."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.artifacts import ArtifactStore
from app.connectors import ConnectorRegistry
from app.database import SQLiteStore
from app.goal_service import decide_goal_plan, submit_goal
from app.work_cycle import WorkCycle
from tests.template_fixtures import fixture_templates

NO_TEMPLATE = '{"template": null, "time": null, "weekdays": null, "topic": null, "source": null}'
DONE = '{"done": true, "answer": "Готово.", "goal_met": true}'
GOAL = "составь короткий список идей для заметки"


class _Model:
    """Answers the goal planner (`reply`); counts every call so tests can see the loop running."""

    def __init__(self, reply: str = NO_TEMPLATE, *, available: bool = True, error: bool = False) -> None:
        self.reply = reply
        self.available = available
        self.error = error
        self.calls = 0

    def model_available(self) -> bool:
        return self.available

    def chat(self, messages):
        self.calls += 1
        if self.error:
            raise RuntimeError("model down")
        return self.reply

    def close(self) -> None:
        pass


class LoopGoalItemTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = SQLiteStore(self.root / "assistant.sqlite3")
        self.store.initialize()
        self.store.set_work_cycle_enabled(True)
        self.connectors = ConnectorRegistry()

    def _cycle(self, model) -> WorkCycle:
        return WorkCycle(self.store, model, connectors=self.connectors,
                         artifacts=ArtifactStore(self.store, root=self.root / "artifacts"))

    def _submit(self, model) -> dict:
        return submit_goal(self.store, self.connectors, fixture_templates(), GOAL, model=model, gap_limit=5)

    def test_goal_without_template_waits_for_owner_then_loop_completes(self) -> None:
        result = self._submit(_Model())
        self.assertEqual(result["status"], "awaiting_approval")
        item = self.store.get_work_item(result["work_item_id"])
        self.assertEqual(item["execution"], "loop")
        self.assertEqual(item["status"], "awaiting_approval")

        runner = _Model(DONE)
        self._cycle(runner).tick(max_steps=1)
        self.assertEqual(runner.calls, 0, "nothing runs before the owner approves")

        self.assertIn("одобрена", decide_goal_plan(self.store, result["work_item_id"][:8], True))
        loop_model = _Model(DONE)
        self._cycle(loop_model).tick(max_steps=1)
        self.assertEqual(loop_model.calls, 1)
        self.assertEqual(self.store.get_work_item(result["work_item_id"])["status"], "completed")
        self._cycle(loop_model).tick(max_steps=1)
        self.assertEqual(loop_model.calls, 1, "a completed task is not run again")

    def test_rejected_loop_goal_is_cancelled_and_never_runs(self) -> None:
        result = self._submit(_Model())
        decide_goal_plan(self.store, result["work_item_id"][:8], False)
        model = _Model(DONE)
        self._cycle(model).tick(max_steps=1)
        self.assertEqual(model.calls, 0)
        self.assertEqual(self.store.get_work_item(result["work_item_id"])["status"], "cancelled")

    def test_failing_model_pauses_the_loop_item_and_is_not_retried_every_tick(self) -> None:
        result = self._submit(_Model())
        decide_goal_plan(self.store, result["work_item_id"][:8], True)
        broken = _Model(error=True)
        cycle = self._cycle(broken)
        cycle.tick(max_steps=1)
        self.assertEqual(self.store.get_work_item(result["work_item_id"])["status"], "paused")
        calls_after_first = broken.calls
        cycle.tick(max_steps=1)
        self.assertEqual(broken.calls, calls_after_first, "a paused task is not run again by itself")

    def test_unanswering_model_gives_a_proposal_not_a_loop_task(self) -> None:
        result = self._submit(_Model(available=False))
        self.assertEqual(result["status"], "proposal")
        self.assertEqual(self.store.list_work_items(), [])

    def test_owner_pause_stops_the_loop(self) -> None:
        result = self._submit(_Model())
        decide_goal_plan(self.store, result["work_item_id"][:8], True)
        self.store.set_work_item_status(result["work_item_id"], "pause")
        model = _Model(DONE)
        self._cycle(model).tick(max_steps=1)
        self.assertEqual(model.calls, 0)


if __name__ == "__main__":
    unittest.main()
