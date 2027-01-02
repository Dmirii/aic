"""Autonomy inside one task (stage 2, item 6): plan, act, observe, repeat until done."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from app.artifacts import ArtifactStore
from app.connectors import ConnectorRegistry
from app.database import SQLiteStore
from app.task_agent import run_task_loop
from app.work_cycle import WorkCycle


class SequenceModel:
    """Answers in order; the last answer repeats. Records every prompt."""

    def __init__(self, *answers: str) -> None:
        self.answers = list(answers)
        self.prompts: list[list[dict]] = []

    def chat(self, messages):
        self.prompts.append(messages)
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


DRAFT = '{"tool": "draft.write_internal", "arguments": {}}'
DONE = '{"done": true, "answer": "Черновик готов.", "goal_met": true}'
SEND = '{"tool": "external.send_message", "arguments": {"chat_id": 999, "template": "заметки"}}'


class TaskLoopTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = SQLiteStore(Path(tmp.name) / "assistant.sqlite3")
        self.store.initialize()
        self.store.set_work_cycle_enabled(True)
        self.connectors = ConnectorRegistry()
        self.now = datetime(2026, 12, 21, 9, 0).astimezone()

    def _item(self, approved: bool = True) -> str:
        # A user task within the standing level is approved by AIC itself; owner_approval_required keeps it in draft.
        item = self.store.create_work_item(
            "Заметки", "Подготовить заметки", origin="user", requested_level=2, step_budget=5,
            owner_approval_required=not approved,
        )
        return item["id"]

    def _cycle(self, model) -> WorkCycle:
        return WorkCycle(
            self.store,
            model,
            connectors=self.connectors,
            artifacts=ArtifactStore(self.store, root=Path(self.store.path).parent / "artifacts"),
            clock=lambda: self.now,
        )

    def test_model_plans_one_step_then_finishes(self) -> None:
        item_id = self._item()
        model = SequenceModel(DRAFT, "Черновик текста заметок.", DONE)
        result = run_task_loop(self.store, self.connectors, model, self._cycle(model), item_id, "Подготовить заметки")
        self.assertEqual((result["outcome"], result["answer"], result["executed"]), ("done", "Черновик готов.", 1))
        # The second round sees the finished step's result as data.
        self.assertIn("Черновик текста заметок.", model.prompts[2][1]["content"])
        self.assertEqual(self.store.get_work_item(item_id)["status"], "completed")

    def test_send_is_refused_and_nothing_runs(self) -> None:
        item_id = self._item()
        model = SequenceModel(SEND)
        result = run_task_loop(self.store, self.connectors, model, self._cycle(model), item_id, "Отправь заметки")
        self.assertEqual(result["outcome"], "refused")
        self.assertEqual(result["executed"], 0)
        self.assertEqual(self.store.get_work_item(item_id)["steps"], [])

    def test_unapproved_task_stops_for_the_owner(self) -> None:
        item_id = self._item(approved=False)
        model = SequenceModel(DRAFT, DONE)
        result = run_task_loop(self.store, self.connectors, model, self._cycle(model), item_id, "Заметки")
        self.assertEqual(result["outcome"], "owner_needed")
        self.assertEqual(result["executed"], 1)

    def test_loop_is_bounded(self) -> None:
        item_id = self._item()
        # An identical repeat is refused before it becomes a second step (roadmap item 8).
        model = SequenceModel(DRAFT)
        result = run_task_loop(self.store, self.connectors, model, self._cycle(model), item_id, "Заметки", max_steps=2)
        self.assertEqual((result["outcome"], result["executed"]), ("repeated", 1))
        self.assertEqual(len(self.store.get_work_item(item_id)["steps"]), 1)
        # Still open: the loop closes the task only when the model says done.
        self.assertEqual(self.store.get_work_item(item_id)["status"], "active")

    def test_unfinished_text_is_not_done(self) -> None:
        item_id = self._item()
        model = SequenceModel("Я готов, но без JSON.")
        result = run_task_loop(self.store, self.connectors, model, self._cycle(model), item_id, "Заметки", max_steps=1)
        self.assertEqual(result["outcome"], "refused")


if __name__ == "__main__":
    unittest.main()
