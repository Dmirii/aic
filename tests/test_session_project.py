from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.commands import CHANNEL_CHAT, CHANNEL_MAIL, CHANNEL_TELEGRAM, build_router, default_registry
from app.database import SQLiteStore
from app.task_control import session_command_text


class SessionProjectTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = SQLiteStore(Path(tmp.name) / "assistant.sqlite3")
        self.store.initialize()
        self.router = build_router(
            None, None, None, None,
            lambda name, channel, args, session_id: session_command_text(self.store, name, channel, args, session_id),
        )
        self.session = "11111111-2222-3333-4444-555555555555"

    def _item(self, title: str, status: str = "draft") -> dict:
        item = self.store.create_work_item(
            title, "цель", origin="aic", requested_level=3, step_budget=3, owner_approval_required=True
        )
        with self.store._connection() as connection:
            with connection:
                connection.execute("UPDATE work_items SET status = ? WHERE id = ?", (status, item["id"]))
        return item

    def _step(self, item_id: str, position: int, title: str, status: str) -> None:
        with self.store._connection() as connection:
            with connection:
                connection.execute(
                    """INSERT INTO work_steps (id, work_item_id, position, title, action_kind, params_json,
                       status, created_at, updated_at) VALUES (?, ?, ?, ?, 'draft.write_internal', NULL, ?, ?, ?)""",
                    (f"{item_id}-{position}", item_id, position, title, status, "2026-12-26T10:00:00+00:00",
                     "2026-12-26T10:00:00+00:00"),
                )

    def test_project_and_progress_are_chat_only(self) -> None:
        registry = default_registry()
        self.assertTrue(registry.supports("project", CHANNEL_CHAT))
        self.assertTrue(registry.supports("progress", CHANNEL_CHAT))
        self.assertFalse(registry.supports("project", CHANNEL_TELEGRAM))
        self.assertFalse(registry.supports("progress", CHANNEL_MAIL))

    def test_progress_without_project_points_to_tasks(self) -> None:
        self.assertIn("не выбрана", self.router.execute("/progress", CHANNEL_CHAT, self.session))

    def test_project_binds_the_session_to_one_open_task(self) -> None:
        item = self._item("Курс USD/RUB")
        reply = self.router.execute(f"/project {item['id'][:8]}", CHANNEL_CHAT, self.session)
        self.assertIn("выбрана", reply)
        self.assertEqual(self.store.session_project_id(CHANNEL_CHAT, self.session), item["id"])

    def test_project_rejects_short_or_unknown_numbers(self) -> None:
        self.assertIn("Укажите номер", self.router.execute("/project ab", CHANNEL_CHAT, self.session))
        self.assertIn("нет", self.router.execute("/project ffffffff", CHANNEL_CHAT, self.session))

    def test_progress_shows_status_steps_and_marks(self) -> None:
        item = self._item("Курс USD/RUB", status="active")
        self._step(item["id"], 1, "Получить курс", "done")
        self._step(item["id"], 2, "Написать черновик", "pending")
        self._step(item["id"], 3, "Отправить владельцу", "failed")
        self.router.execute(f"/project {item['id'][:8]}", CHANNEL_CHAT, self.session)
        reply = self.router.execute("/progress", CHANNEL_CHAT, self.session)
        self.assertIn("выполняется", reply)
        self.assertIn("✓ 1. Получить курс", reply)
        self.assertIn("… 2. Написать черновик", reply)
        self.assertIn("✗ 3. Отправить владельцу", reply)

    def test_binding_is_per_session(self) -> None:
        item = self._item("Курс")
        self.router.execute(f"/project {item['id'][:8]}", CHANNEL_CHAT, self.session)
        self.assertIn("не выбрана", self.router.execute("/progress", CHANNEL_CHAT, "other-session"))


if __name__ == "__main__":
    unittest.main()
