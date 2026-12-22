"""Level-1 work cycle with a minimal evaluation set.

Each test is one measurable expectation about the cycle:
  E1 disabled by default: no model call, no execution
  E2 approved level-1 steps execute, store results, journal without draft text
  E3 step budget stops execution and pauses the item
  E4 self-change kinds only produce proposals, never execution
  E5 kinds without a handler (external send) are held, not executed
  E6 a failing model blocks one step and the cycle continues
  E7 kill switch disables the cycle and pauses active items
  E8 v6 databases migrate to the result columns
"""

import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.database import SQLiteStore
from app.work_cycle import WorkCycle


class FakeModel:
    def __init__(self, fail: bool = False) -> None:
        self.calls = 0
        self.fail = fail

    def chat(self, messages):
        self.calls += 1
        if self.fail:
            raise RuntimeError("model unavailable")
        return "ЧЕРНОВИК-СЕКРЕТНЫЙ-ТЕКСТ"

    def model_available(self) -> bool:
        return True

    def close(self) -> None:
        pass


class WorkCycleEvalTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = SQLiteStore(Path(self._tmp.name) / "assistant.sqlite3")
        self.store.initialize()

    def _aic_item(self, steps, budget: int = 10, level: int = 1):
        item = self.store.create_work_item(
            "Поддержка знаний", "Подготовить черновики", origin="aic", requested_level=level, step_budget=budget
        )
        for title, kind in steps:
            self.store.add_work_step(item["id"], title, kind)
        return item["id"]

    def _journal_text(self) -> str:
        with sqlite3.connect(self.store.path) as connection:
            return " ".join(row[0] + " " + row[1] for row in connection.execute("SELECT event_type, summary FROM journal_entries"))

    def test_e1_cycle_is_disabled_by_default(self) -> None:
        self._aic_item([("Черновик", "draft.write_internal")])
        model = FakeModel()
        result = WorkCycle(self.store, model).tick(3)
        self.assertEqual(result["status"], "disabled")
        self.assertEqual(model.calls, 0)

    def test_e2_approved_level_one_steps_execute_and_journal_omits_draft_text(self) -> None:
        item_id = self._aic_item(
            [
                ("Черновик главы", "draft.write_internal"),
                ("Заметка в журнал", "journal.write"),
                ("Кандидат памяти", "memory.propose"),
            ]
        )
        self.store.set_work_cycle_enabled(True)
        model = FakeModel()
        result = WorkCycle(self.store, model).tick(5)
        self.assertEqual(result["executed"], 3)
        self.assertEqual(model.calls, 1)
        steps = self.store.get_work_item(item_id)["steps"]
        self.assertTrue(all(step["executed_at"] for step in steps))
        self.assertIn("ЧЕРНОВИК-СЕКРЕТНЫЙ-ТЕКСТ", steps[0]["result_text"])
        self.assertIn("work_step_done", self._journal_text())
        self.assertNotIn("ЧЕРНОВИК-СЕКРЕТНЫЙ-ТЕКСТ", self._journal_text())

    def test_e3_budget_stops_execution_and_pauses_item(self) -> None:
        item_id = self._aic_item(
            [("Шаг 1", "journal.write"), ("Шаг 2", "journal.write"), ("Шаг 3", "journal.write")], budget=2
        )
        self.store.set_work_cycle_enabled(True)
        WorkCycle(self.store, FakeModel()).tick(5)
        item = self.store.get_work_item(item_id)
        self.assertEqual(item["steps_used"], 2)
        self.assertEqual(item["status"], "paused")
        self.assertEqual(item["error_code"], "budget_exhausted")

    def test_e4_self_change_is_proposed_not_executed(self) -> None:
        item_id = self._aic_item([("Сменить модель", "self.change_model")])
        self.store.set_work_cycle_enabled(True)
        model = FakeModel()
        WorkCycle(self.store, model).tick(3)
        item = self.store.get_work_item(item_id)
        self.assertEqual(model.calls, 0)
        self.assertEqual(item["steps_used"], 0)
        self.assertEqual(item["pending_approvals"][0]["kind"], "self_change_proposal")

    def test_e5_external_send_without_handler_is_held(self) -> None:
        item_id = self._aic_item([("Письмо клиенту", "external.send_message")], level=2)
        self.store.set_work_cycle_enabled(True)
        model = FakeModel()
        result = WorkCycle(self.store, model).tick(3)
        self.assertEqual(result["executed"], 0)
        self.assertEqual(model.calls, 0)
        self.assertEqual(self.store.get_work_item(item_id)["steps_used"], 0)

    def test_e6_model_failure_blocks_one_step_and_cycle_continues(self) -> None:
        item_id = self._aic_item(
            [("Черновик", "draft.write_internal"), ("Журнал", "journal.write")]
        )
        self.store.set_work_cycle_enabled(True)
        result = WorkCycle(self.store, FakeModel(fail=True)).tick(5)
        self.assertEqual(result["executed"], 1)
        statuses = [step["status"] for step in self.store.get_work_item(item_id)["steps"]]
        self.assertEqual(statuses, ["blocked", "authorized"])
        self.assertIn("work_step_failed", self._journal_text())

    def test_e7_kill_switch_disables_cycle_and_pauses_active_items(self) -> None:
        item_id = self._aic_item([("Журнал", "journal.write")])
        self.store.set_work_cycle_enabled(True)
        result = self.store.kill_switch()
        self.assertEqual(result["paused_items"], 1)
        self.assertFalse(self.store.work_cycle_enabled())
        self.assertEqual(self.store.get_work_item(item_id)["status"], "paused")
        model = FakeModel()
        self.assertEqual(WorkCycle(self.store, model).tick(3)["status"], "disabled")

    def test_e8_v6_database_migrates_to_result_columns(self) -> None:
        path = Path(self._tmp.name) / "legacy.sqlite3"
        current = SQLiteStore(path)
        current.initialize()
        with sqlite3.connect(path) as connection:
            connection.execute("ALTER TABLE work_steps DROP COLUMN result_text")
            connection.execute("ALTER TABLE work_steps DROP COLUMN executed_at")
            connection.execute("UPDATE schema_meta SET value = '6' WHERE key = 'schema_version'")
        SQLiteStore(path).initialize()
        with sqlite3.connect(path) as connection:
            columns = {row[1] for row in connection.execute("PRAGMA table_info(work_steps)")}
            version = connection.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()[0]
        self.assertTrue({"result_text", "executed_at"} <= columns)
        self.assertEqual(version, "7")

if __name__ == "__main__":
    unittest.main()
