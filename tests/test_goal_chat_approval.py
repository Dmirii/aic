"""Owner decides a `/goal` plan in the same chat: /approve and /reject by plan number."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.commands import build_router
from app.database import SQLiteStore
from app.goal_planner import missing_block_message
from app.goal_service import decide_goal_plan, describe_goal_result


class GoalChatApprovalTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = SQLiteStore(Path(tmp.name) / "assistant.sqlite3")
        self.store.initialize()

    def _awaiting_plan(self, title: str = "Курс USD/RUB") -> dict:
        item = self.store.create_work_item(
            title,
            "курс USD/RUB каждый день в 10:00",
            origin="aic",
            requested_level=3,
            step_budget=3,
            owner_approval_required=True,
        )
        self.store.add_work_step(item["id"], "Найти курс", "source.read_connector", "{}")
        self.store.request_work_item_scope(item["id"])
        return item

    def test_reply_names_the_plan_number_and_both_decisions(self) -> None:
        text = describe_goal_result(
            {"status": "awaiting_approval", "work_item_id": "1a2b3c4d-0000", "title": "Курс", "steps": ["Найти курс"]}
        )
        self.assertIn("Одобрить: /approve 1a2b3c4d", text)
        self.assertIn("Отменить: /reject 1a2b3c4d", text)
        self.assertNotIn("дашборд", text)

    def test_approve_by_prefix_activates_the_plan(self) -> None:
        item = self._awaiting_plan()
        reply = decide_goal_plan(self.store, item["id"][:8], True)
        self.assertIn("одобрена", reply)
        self.assertEqual(self.store.get_work_item(item["id"])["status"], "active")

    def test_reject_by_prefix_does_not_activate_the_plan(self) -> None:
        item = self._awaiting_plan()
        reply = decide_goal_plan(self.store, item["id"][:8], False)
        self.assertIn("отклонена", reply)
        self.assertNotEqual(self.store.get_work_item(item["id"])["status"], "active")

    def test_unknown_or_short_number_changes_nothing(self) -> None:
        item = self._awaiting_plan()
        self.assertIn("не ждёт решения", decide_goal_plan(self.store, "ffffffff", True))
        self.assertIn("Укажите номер", decide_goal_plan(self.store, "1a2", True))
        self.assertEqual(self.store.get_work_item(item["id"])["status"], "awaiting_approval")

    def test_router_serves_approve_and_reject_on_every_channel(self) -> None:
        item = self._awaiting_plan()
        router = build_router(None, lambda prefix, approve: decide_goal_plan(self.store, prefix, approve))
        for channel in ("chat", "telegram", "mail"):
            with self.subTest(channel=channel):
                self.assertIsNotNone(router.execute(f"/approve {item['id'][:8]}", channel))
        self.assertEqual(self.store.get_work_item(item["id"])["status"], "active")

    def test_missing_telegram_block_says_how_to_configure_it(self) -> None:
        text = missing_block_message("Отправить курс", "telegram-owner")
        self.assertIn("не настроен или недоступен", text)
        self.assertIn("AIC_TELEGRAM_BOT_TOKEN", text)
        self.assertNotIn("сейчас недоступен", text)


if __name__ == "__main__":
    unittest.main()
