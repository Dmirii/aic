"""A task remembers the channel its `/goal` came from (owner decision 2026-12-29).

The result of a task goes back to that channel when the goal names none.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.commands import CHANNEL_CHAT, CHANNEL_MAIL, CHANNEL_TELEGRAM, build_router
from app.connectors import ConnectorRegistry, ConnectorUnavailable, LocalChatConnector, MailAllowlistConnector, TelegramOwnerConnector
from app.database import SQLiteStore
from app.goal_service import reply_target_var
from app.work_cycle import WorkCycle


class GoalReplyChannelTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = SQLiteStore(Path(self._tmp.name) / "assistant.sqlite3")
        self.store.initialize()
        self.seen: list[str | None] = []

        def handler(goal: str) -> dict:
            self.seen.append(reply_target_var.get()[0])
            return {"status": "proposal", "missing": ["test"]}

        self.router = build_router(handler)

    def test_goal_sets_the_channel_for_the_handler_and_resets_it_after(self) -> None:
        self.router.execute("/goal сделай курс", CHANNEL_TELEGRAM, is_owner=True)
        self.router.execute("/goal сделай курс", CHANNEL_CHAT, is_owner=True)
        self.router.execute("/goal сделай курс", CHANNEL_MAIL, is_owner=True)
        self.assertEqual(self.seen, ["telegram", "chat", "mailru"])
        self.assertEqual(reply_target_var.get(), (None, None))

    def test_store_keeps_the_reply_channel_and_rejects_unknown_ones(self) -> None:
        item = self.store.create_work_item("Т", "Г", origin="user", requested_level=1, step_budget=3, reply_channel="telegram")
        self.assertEqual(self.store.get_work_item(item["id"])["reply_channel"], "telegram")
        plain = self.store.create_work_item("Т", "Г", origin="user", requested_level=1, step_budget=3)
        self.assertIsNone(plain["reply_channel"])
        with self.assertRaises(ValueError):
            self.store.create_work_item("Т", "Г", origin="user", requested_level=1, step_budget=3, reply_channel="sms")


class ReplyDeliveryTests(unittest.TestCase):
    OWNER_MAIL = "dimaa@dimaa.ru"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = SQLiteStore(Path(self._tmp.name) / "assistant.sqlite3")
        self.store.initialize()
        self.telegram: list[tuple[int, str]] = []
        self.mail: list[tuple[str, str, str]] = []
        registry = ConnectorRegistry()
        registry.register(LocalChatConnector(lambda session_id, text: self.store.add_assistant_message("local", session_id, text)))
        registry.register(
            TelegramOwnerConnector(lambda chat_id, text: self.telegram.append((chat_id, text)), frozenset({42}), lambda: True)
        )
        registry.register(
            MailAllowlistConnector(
                lambda recipient, subject, text: self.mail.append((recipient, subject, text)),
                frozenset({self.OWNER_MAIL}),
                lambda: True,
                owner_recipient=self.OWNER_MAIL,
            )
        )
        self.cycle = WorkCycle(self.store, None, connectors=registry)

    def _task(self, channel, session=None) -> dict:
        return self.store.create_work_item(
            "Курс", "Курс USD/RUB", origin="user", requested_level=1, step_budget=3,
            reply_channel=channel, reply_session=session,
        )

    def test_chat_result_is_written_into_the_session_the_goal_came_from(self) -> None:
        session = "5f1c9a3e-0000-4000-8000-000000000001"
        item = self._task("chat", session)
        reply = self.cycle.deliver_to_reply_channel(item, "Курс 90,1")
        self.assertEqual(reply, "Записано в локальный чат")
        history = self.store.get_history("local", session, 10)
        self.assertEqual([row["content"] for row in history if row["role"] == "assistant"], ["Курс 90,1"])

    def test_telegram_and_mail_results_go_back_to_their_channel(self) -> None:
        self.cycle.deliver_to_reply_channel(self._task("telegram"), "Курс 90,1")
        self.assertEqual(self.telegram, [(42, "Курс 90,1")])
        item = self._task("mailru")
        self.cycle.deliver_to_reply_channel(item, "Курс 90,1")
        self.assertEqual(self.mail[0][0], self.OWNER_MAIL)
        self.assertEqual(self.mail[0][1], f"AIC: задача ({item['id'][:8]})")

    def test_task_without_a_reply_channel_sends_nothing(self) -> None:
        reply = self.cycle.deliver_to_reply_channel(self._task(None), "Курс")
        self.assertIn("канал ответа не указан", reply)
        self.assertEqual((self.telegram, self.mail), ([], []))

    def test_chat_task_without_its_session_is_held_not_sent(self) -> None:
        with self.assertRaises(ConnectorUnavailable):
            self.cycle.deliver_to_reply_channel(self._task("chat", None), "Курс")

    def test_router_passes_the_chat_session_to_the_goal(self) -> None:
        seen = []
        router = build_router(lambda goal: seen.append(reply_target_var.get()) or {"status": "proposal", "missing": []})
        router.execute("/goal курс", CHANNEL_CHAT, session_id="sess-1", is_owner=True)
        self.assertEqual(seen, [("chat", "sess-1")])
        router.execute("/goal курс", CHANNEL_TELEGRAM, session_id="tg-1", is_owner=True)
        self.assertEqual(seen[-1], ("telegram", None))


if __name__ == "__main__":
    unittest.main()
