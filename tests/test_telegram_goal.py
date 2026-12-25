"""Telegram `/goal`: the owner's message goes to the goal service; the reply is short and safe."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from app.database import SQLiteStore
from app.commands import build_router
from app.goal_service import describe_goal_result
from app.settings import Settings
from app.telegram_adapter import TelegramBotAdapter

TOKEN = "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ_abcdef"
USER_ID = 42
OTHER_USER_ID = 7


class TelegramGoalTests(unittest.TestCase):
    def _adapter(self, tmp: str, handler):
        base = Settings.from_env()
        settings = dataclasses.replace(
            base,
            database_path=Path(tmp) / "aic.sqlite3",
            telegram_bot_token=TOKEN,
            telegram_allowed_user_ids=frozenset({USER_ID}),
        )
        store = SQLiteStore(settings.database_path)
        store.initialize()
        calls: list[tuple[str, dict]] = []

        def transport(request: httpx.Request) -> httpx.Response:
            method = request.url.path.rsplit("/", 1)[-1]
            calls.append((method, json.loads(request.content)))
            return httpx.Response(200, json={"ok": True, "result": {}})

        adapter = TelegramBotAdapter(
            settings,
            store,
            processor=None,  # /goal does not use the chat processor
            client=httpx.AsyncClient(transport=httpx.MockTransport(transport)),
            command_router=build_router(handler),
        )
        return adapter, calls

    @staticmethod
    def _update(text: str, user_id: int = USER_ID) -> dict:
        return {
            "update_id": 1,
            "message": {
                "message_id": 1,
                "from": {"id": user_id, "is_bot": False},
                "chat": {"id": user_id, "type": "private"},
                "date": 1798102410,
                "text": text,
            },
        }

    @staticmethod
    def _replies(calls: list[tuple[str, dict]]) -> list[str]:
        return [body["text"] for method, body in calls if method == "sendMessage"]

    def test_goal_is_passed_on_and_reply_says_it_waits_for_approval(self) -> None:
        seen: list[str] = []

        def handler(goal: str) -> dict:
            seen.append(goal)
            return {
                "status": "awaiting_approval",
                "title": "Курс USD/RUB по данным ЦБ РФ",
                "schedule_label": "вт в 09:00",
                "steps": ["Найти курс", "Сохранить", "Отправить"],
            }

        with TemporaryDirectory() as tmp:
            adapter, calls = self._adapter(tmp, handler)
            asyncio.run(adapter._process_update(self._update("/goal курс USD/RUB по вторникам")))
        self.assertEqual(seen, ["курс USD/RUB по вторникам"])
        reply = self._replies(calls)[0]
        self.assertIn("ждёт вашего решения", reply)
        self.assertIn("Расписание: вт в 09:00", reply)
        self.assertIn("Ничего не выполнится", reply)

    def test_empty_goal_shows_usage_and_does_not_call_handler(self) -> None:
        seen: list[str] = []
        with TemporaryDirectory() as tmp:
            adapter, calls = self._adapter(tmp, lambda goal: seen.append(goal) or {})
            asyncio.run(adapter._process_update(self._update("/goal")))
        self.assertEqual(seen, [])
        self.assertIn("Напишите цель", self._replies(calls)[0])

    def test_validation_error_is_shown_as_is(self) -> None:
        def handler(goal: str) -> dict:
            raise ValueError("Цель: от 1 до 400 символов.")

        with TemporaryDirectory() as tmp:
            adapter, calls = self._adapter(tmp, handler)
            asyncio.run(adapter._process_update(self._update("/goal " + "а" * 500)))
        self.assertEqual(self._replies(calls), ["Цель: от 1 до 400 символов."])

    def test_unexpected_failure_gives_safe_message_without_details(self) -> None:
        def handler(goal: str) -> dict:
            raise RuntimeError("secret internal detail")

        with TemporaryDirectory() as tmp:
            adapter, calls = self._adapter(tmp, handler)
            asyncio.run(adapter._process_update(self._update("/goal курс USD/RUB")))
        reply = self._replies(calls)[0]
        self.assertIn("Не удалось составить план", reply)
        self.assertNotIn("secret", reply)

    def test_no_handler_says_planning_is_unavailable(self) -> None:
        with TemporaryDirectory() as tmp:
            adapter, calls = self._adapter(tmp, None)
            asyncio.run(adapter._process_update(self._update("/goal курс USD/RUB")))
        self.assertIn("недоступно", self._replies(calls)[0])

    def test_other_users_never_reach_the_handler(self) -> None:
        seen: list[str] = []
        with TemporaryDirectory() as tmp:
            adapter, calls = self._adapter(tmp, lambda goal: seen.append(goal) or {})
            asyncio.run(adapter._process_update(self._update("/goal курс USD/RUB", user_id=OTHER_USER_ID)))
        self.assertEqual(seen, [])
        self.assertEqual(self._replies(calls), [])


class DescribeGoalResultTests(unittest.TestCase):
    def test_proposal_text_lists_missing_blocks(self) -> None:
        text = describe_goal_result({"status": "proposal", "missing": ["Отправить: блок «telegram-owner» недоступен"]})
        self.assertIn("задача не создана", text)
        self.assertIn("telegram-owner", text)

    def test_limit_text_is_passed_through(self) -> None:
        text = describe_goal_result({"status": "proposal_limit_reached", "message": "Лимит."})
        self.assertEqual(text, "Лимит.")

    def test_unknown_status_is_safe(self) -> None:
        self.assertEqual(describe_goal_result({"status": "??"}), "Не удалось составить план.")


if __name__ == "__main__":
    unittest.main()
