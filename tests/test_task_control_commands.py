from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.commands import CHANNEL_CHAT, CHANNEL_MAIL, CHANNEL_TELEGRAM, build_router, default_registry
from app.database import SQLiteStore
from app.task_control import task_command_text


class TaskControlCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = SQLiteStore(Path(tmp.name) / "assistant.sqlite3")
        self.store.initialize()
        self.router = build_router(None, None, None, lambda name, args: task_command_text(self.store, name, args))

    def _item(self, title: str, *, status: str = "awaiting_approval") -> dict:
        item = self.store.create_work_item(
            title, "цель", origin="aic", requested_level=3, step_budget=3, owner_approval_required=True
        )
        if status != "awaiting_approval":
            with self.store._connection() as connection:
                with connection:
                    connection.execute("UPDATE work_items SET status = ? WHERE id = ?", (status, item["id"]))
        return item

    def test_commands_are_registered_for_every_channel(self) -> None:
        registry = default_registry()
        for name in ("tasks", "pause", "resume", "stop"):
            for channel in (CHANNEL_CHAT, CHANNEL_TELEGRAM, CHANNEL_MAIL):
                self.assertTrue(registry.supports(name, channel), (name, channel))

    def test_tasks_lists_open_items_with_short_number_and_status(self) -> None:
        item = self._item("Курс USD/RUB")
        reply = self.router.execute("/tasks", CHANNEL_CHAT)
        self.assertIn(item["id"][:8], reply)
        self.assertIn("черновик", reply)

    def test_tasks_with_nothing_open(self) -> None:
        self.assertEqual(self.router.execute("/tasks", CHANNEL_CHAT), "Открытых задач нет.")
        self.assertIn("только владельцу", self.router.execute("/tasks", CHANNEL_MAIL))

    def test_pause_needs_a_running_task_and_a_long_enough_number(self) -> None:
        self.assertIn("Укажите номер", self.router.execute("/pause abc", CHANNEL_CHAT))
        item = self._item("Курс", status="awaiting_approval")
        reply = self.router.execute(f"/pause {item['id'][:8]}", CHANNEL_CHAT)
        self.assertIn("Выполняющейся задачи с таким номером нет", reply)

    def test_pause_pauses_a_running_task(self) -> None:
        item = self._item("Курс", status="active")
        reply = self.router.execute(f"/pause {item['id'][:8]}", CHANNEL_CHAT)
        self.assertIn("приостановлена", reply)
        self.assertEqual(self.store.get_work_item(item["id"])["status"], "paused")

    def test_resume_returns_a_paused_task_to_running(self) -> None:
        item = self._item("Курс", status="paused")
        reply = self.router.execute(f"/resume {item['id'][:8]}", CHANNEL_CHAT)
        self.assertIn("снова выполняется", reply)
        self.assertEqual(self.store.get_work_item(item["id"])["status"], "active")

    def test_resume_ignores_running_tasks(self) -> None:
        item = self._item("Курс", status="active")
        reply = self.router.execute(f"/resume {item['id'][:8]}", CHANNEL_CHAT)
        self.assertIn("Приостановленной задачи с таким номером нет", reply)

    def test_stop_disables_the_cycle_and_pauses_running_tasks(self) -> None:
        item = self._item("Курс", status="active")
        self.assertIn("только владельцу", self.router.execute("/stop", CHANNEL_TELEGRAM))
        reply = self.router.execute("/stop", CHANNEL_TELEGRAM, is_owner=True)
        self.assertIn("Приостановлено задач: 1", reply)
        self.assertFalse(self.store.work_cycle_enabled())
        self.assertEqual(self.store.get_work_item(item["id"])["status"], "paused")


if __name__ == "__main__":
    unittest.main()
