"""A task remembers the channel its `/goal` came from (owner decision 2026-12-29).

The result of a task goes back to that channel when the goal names none.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.commands import CHANNEL_CHAT, CHANNEL_MAIL, CHANNEL_TELEGRAM, build_router
from app.database import SQLiteStore
from app.goal_service import reply_channel_var


class GoalReplyChannelTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = SQLiteStore(Path(self._tmp.name) / "assistant.sqlite3")
        self.store.initialize()
        self.seen: list[str | None] = []

        def handler(goal: str) -> dict:
            self.seen.append(reply_channel_var.get())
            return {"status": "proposal", "missing": ["test"]}

        self.router = build_router(handler)

    def test_goal_sets_the_channel_for_the_handler_and_resets_it_after(self) -> None:
        self.router.execute("/goal сделай курс", CHANNEL_TELEGRAM, is_owner=True)
        self.router.execute("/goal сделай курс", CHANNEL_CHAT, is_owner=True)
        self.router.execute("/goal сделай курс", CHANNEL_MAIL, is_owner=True)
        self.assertEqual(self.seen, ["telegram", "chat", "mailru"])
        self.assertIsNone(reply_channel_var.get())

    def test_store_keeps_the_reply_channel_and_rejects_unknown_ones(self) -> None:
        item = self.store.create_work_item("Т", "Г", origin="user", requested_level=1, step_budget=3, reply_channel="telegram")
        self.assertEqual(self.store.get_work_item(item["id"])["reply_channel"], "telegram")
        plain = self.store.create_work_item("Т", "Г", origin="user", requested_level=1, step_budget=3)
        self.assertIsNone(plain["reply_channel"])
        with self.assertRaises(ValueError):
            self.store.create_work_item("Т", "Г", origin="user", requested_level=1, step_budget=3, reply_channel="sms")


if __name__ == "__main__":
    unittest.main()
