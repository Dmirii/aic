"""Owner decisions on a task that is running or has failed (2026-12-29).

- a step that fails for good is reported to the owner with the two ways to decide: /retry and /cancel;
- /retry puts the failed step back in the queue; steps before it are not run again;
- /cancel stops a task for good: its unfinished steps never start; the journal keeps the record;
- a paused task is not retried directly: it is resumed first.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.database import SQLiteStore
from app.task_control import cancel_text, retry_text
from app.work_cycle import WorkCycle


class FakeModel:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail

    def chat(self, messages):
        if self.fail:
            raise RuntimeError("model unavailable")
        return "Черновик текста"

    def model_available(self) -> bool:
        return True

    def close(self) -> None:
        pass


class TaskDecisionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = SQLiteStore(Path(self._tmp.name) / "assistant.sqlite3")
        self.store.initialize()
        self.store.set_work_cycle_enabled(True)
        self.sent: list[str] = []

    def _item(self, steps=(("Черновик", "draft.write_internal"), ("Журнал", "journal.write"))) -> dict:
        item = self.store.create_work_item("Тестовая задача", "Цель", origin="aic", requested_level=1, step_budget=10)
        for title, kind in steps:
            self.store.add_work_step(item["id"], title, kind)
        return item

    def _cycle(self, model: FakeModel) -> WorkCycle:
        cycle = WorkCycle(self.store, model)
        cycle._notify_owner = lambda work_item_id, text: self.sent.append(text) or True
        return cycle

    def test_failed_step_is_reported_with_retry_and_cancel(self) -> None:
        item = self._item()
        self._cycle(FakeModel(fail=True)).tick(3)
        self.assertEqual(len(self.sent), 1)
        short = item["id"][:8]
        self.assertIn("не выполнен", self.sent[0])
        self.assertIn(f"/retry {short}", self.sent[0])
        self.assertIn(f"/cancel {short}", self.sent[0])
        self.assertNotIn("ЧЕРНОВИК", self.sent[0])

    def test_retry_puts_the_failed_step_back_and_it_runs_once(self) -> None:
        item = self._item()
        self._cycle(FakeModel(fail=True)).tick(3)
        reply = retry_text(self.store, item["id"][:8])
        self.assertIn("поставлен на повтор", reply)
        steps = self.store.get_work_item(item["id"])["steps"]
        self.assertEqual([s["status"] for s in steps], ["pending", "pending"])
        result = self._cycle(FakeModel()).tick(3)
        self.assertEqual(result["executed"], 2)
        steps = self.store.get_work_item(item["id"])["steps"]
        self.assertEqual([s["status"] for s in steps], ["done", "done"])

    def test_retry_without_a_failed_step_says_so(self) -> None:
        item = self._item()
        self.assertIn("нет упавшего шага", retry_text(self.store, item["id"][:8]))

    def test_retry_refuses_a_paused_task_and_points_to_resume(self) -> None:
        item = self._item()
        self._cycle(FakeModel(fail=True)).tick(3)
        self.store.set_work_item_status(item["id"], "pause")
        reply = retry_text(self.store, item["id"][:8])
        self.assertIn("/resume", reply)
        self.assertEqual(self.store.get_work_item(item["id"])["steps"][0]["status"], "failed")

    def test_cancel_stops_unfinished_steps_for_good(self) -> None:
        item = self._item()
        reply = cancel_text(self.store, item["id"][:8])
        self.assertIn("отменена", reply)
        refreshed = self.store.get_work_item(item["id"])
        self.assertEqual(refreshed["status"], "cancelled")
        self.assertEqual([s["status"] for s in refreshed["steps"]], ["cancelled", "cancelled"])
        result = self._cycle(FakeModel()).tick(3)
        self.assertEqual(result["executed"], 0)

    def test_cancel_refuses_a_plan_waiting_for_approval(self) -> None:
        item = self.store.create_work_item("План", "Цель", origin="global", requested_level=2, step_budget=5)
        self.store.add_work_step(item["id"], "Шаг", "journal.write")
        self.store.request_work_item_scope(item["id"])
        reply = cancel_text(self.store, item["id"][:8])
        self.assertIn("/reject", reply)
        self.assertEqual(self.store.get_work_item(item["id"])["status"], "awaiting_approval")

    def test_unknown_number_is_a_clear_message(self) -> None:
        self._item()
        self.assertIn("/tasks", retry_text(self.store, "ffffffff"))
        self.assertIn("/tasks", cancel_text(self.store, "ffffffff"))
        self.assertIn("Укажите номер", cancel_text(self.store, "ab"))


if __name__ == "__main__":
    unittest.main()
