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
  E9 background runner ticks only while enabled and stops cleanly
  E10 background runner yields to interactive work
  E11 registry reports which steps have a handler
  E12 interval setting defaults to 60 s; out-of-range values fail fast like other settings
"""

from contextlib import closing
import sqlite3
import tempfile
import unittest
from pathlib import Path

import os
import time
from unittest.mock import patch

from app.database import SQLiteStore
from app.settings import Settings
from app.work_cycle import WorkCycle, WorkCycleRunner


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
        with closing(sqlite3.connect(self.store.path)) as connection:
            return " ".join(row[0] + " " + row[1] for row in connection.execute("SELECT event_type, summary FROM journal_entries"))

    def test_journal_names_main_task_for_subtask_steps(self) -> None:
        main_id = self._aic_item([])
        sub = self.store.create_work_item(
            "Подзадача", "Шаг подзадачи", origin="aic", requested_level=1, step_budget=10, parent_id=main_id
        )
        self.store.add_work_step(sub["id"], "Черновик подзадачи", "draft.write_internal")
        self.store.set_work_cycle_enabled(True)
        WorkCycle(self.store, FakeModel()).tick(5)
        with closing(sqlite3.connect(self.store.path)) as connection:
            ids = {row[0] for row in connection.execute(
                "SELECT work_item_id FROM journal_entries WHERE event_type = 'work_step_done'")}
        self.assertEqual(ids, {main_id})
        self.assertEqual(self.store.root_work_item_id(sub["id"]), main_id)
        done = [row for row in self.store.list_journal(50) if row["event_type"] == "work_step_done"]
        self.assertTrue(done)
        self.assertTrue(all(row["work_item_title"] == "Поддержка знаний" for row in done))

    def test_e1_cycle_is_enabled_by_default_and_an_explicit_stop_sticks(self) -> None:
        # Owner decision 2026-12-31: the cycle is on by default; a stop is stored and is not undone by a restart.
        self.assertTrue(self.store.work_cycle_enabled())
        self._aic_item([("Черновик", "draft.write_internal")])
        self.store.set_work_cycle_enabled(False)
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
        self.assertRegex(self._journal_text(), r"work_step_done[^\n]* \d+ мс")
        with closing(sqlite3.connect(self.store.path)) as connection:
            ids = [row[0] for row in connection.execute("SELECT work_item_id FROM journal_entries WHERE event_type = 'work_step_done'")]
        self.assertTrue(ids)
        self.assertTrue(all(value == item_id for value in ids))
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

    def test_e5_action_without_handler_is_held(self) -> None:
        # spend.any is policy-known but has no handler yet, so it must never run.
        item_id = self._aic_item([("Оплата", "spend.any")], level=2)
        self.store.set_work_cycle_enabled(True)
        model = FakeModel()
        result = WorkCycle(self.store, model).tick(3)
        self.assertEqual(result["executed"], 0)
        self.assertEqual(model.calls, 0)
        self.assertEqual(self.store.get_work_item(item_id)["steps_used"], 0)

    def test_e6_model_failure_fails_one_step_and_the_rest_of_the_task_waits(self) -> None:
        # Steps run in order: a later step never runs before an earlier one is done (2026-12-29).
        item_id = self._aic_item(
            [("Черновик", "draft.write_internal"), ("Журнал", "journal.write")]
        )
        self.store.set_work_cycle_enabled(True)
        result = WorkCycle(self.store, FakeModel(fail=True)).tick(5)
        self.assertEqual(result["executed"], 0)
        statuses = [step["status"] for step in self.store.get_work_item(item_id)["steps"]]
        self.assertEqual(statuses, ["failed", "pending"])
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
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("ALTER TABLE work_steps DROP COLUMN result_text")
            connection.execute("ALTER TABLE work_steps DROP COLUMN executed_at")
            connection.execute("UPDATE schema_meta SET value = '6' WHERE key = 'schema_version'")
        SQLiteStore(path).initialize()
        with closing(sqlite3.connect(path)) as connection:
            columns = {row[1] for row in connection.execute("PRAGMA table_info(work_steps)")}
            version = connection.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()[0]
        self.assertTrue({"result_text", "executed_at"} <= columns)
        self.assertEqual(version, "13")

class WorkCycleRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = SQLiteStore(Path(self._tmp.name) / "assistant.sqlite3")
        self.store.initialize()
        self.item = self.store.create_work_item(
            "Журнал", "Цель", origin="aic", requested_level=1, step_budget=50
        )
        for index in range(5):
            self.store.add_work_step(self.item["id"], f"Запись {index}", "journal.write")

    def _executed(self) -> int:
        return self.store.get_work_item(self.item["id"])["steps_used"]

    def test_e9_runner_ticks_only_while_enabled_and_stops_cleanly(self) -> None:
        self.store.set_work_cycle_enabled(False)
        runner = WorkCycleRunner(WorkCycle(self.store, FakeModel()), 0.02)
        runner.start()
        time.sleep(0.15)
        self.assertEqual(self._executed(), 0)  # disabled: nothing runs
        self.store.set_work_cycle_enabled(True)
        deadline = time.time() + 3
        while time.time() < deadline and self._executed() == 0:
            time.sleep(0.02)
        runner.stop()
        self.assertFalse(runner.is_running)
        self.assertGreaterEqual(self._executed(), 1)

    def test_e10_runner_yields_to_interactive_work(self) -> None:
        self.store.set_work_cycle_enabled(True)
        runner = WorkCycleRunner(WorkCycle(self.store, FakeModel()), 0.02, is_busy=lambda: True)
        runner.start()
        time.sleep(0.15)
        runner.stop()
        self.assertEqual(self._executed(), 0)

    def test_e11_registry_reports_handler_per_step(self) -> None:
        item = self.store.create_work_item("Смешанная", "Цель", origin="aic", requested_level=2, step_budget=9)
        self.store.add_work_step(item["id"], "Черновик", "draft.write_internal")
        self.store.add_work_step(item["id"], "Оплата", "spend.any")
        self.store.add_work_step(item["id"], "Модель", "self.change_model")
        handlers = [step["handler"] for step in self.store.get_work_item(item["id"])["steps"]]
        self.assertEqual(handlers, ["internal", "none", "proposal_only"])

    def test_e12_interval_setting_defaults_and_rejects_out_of_range(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AIC_WORK_CYCLE_INTERVAL_SECONDS", None)
            self.assertEqual(Settings.from_env().work_cycle_interval_seconds, 60)
        with patch.dict(os.environ, {"AIC_WORK_CYCLE_INTERVAL_SECONDS": "30"}):
            self.assertEqual(Settings.from_env().work_cycle_interval_seconds, 30)
        for bad in ("1", "999999"):
            with self.subTest(value=bad), patch.dict(os.environ, {"AIC_WORK_CYCLE_INTERVAL_SECONDS": bad}):
                with self.assertRaises(ValueError):
                    Settings.from_env()


if __name__ == "__main__":
    unittest.main()
