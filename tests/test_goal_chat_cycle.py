"""Full cycle of a goal typed in the chat, through the HTTP API only.

chat `/goal` → awaiting approval → restart → owner approves → scheduled run on Tuesday
→ one message to the owner. Telegram and the CBR feed are replaced by recorders, so
nothing leaves the test.
"""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from app.api import create_app
from app.database import SQLiteStore
from app.settings import Settings
from tests.template_fixtures import FakeSearchProvider, scheduled_model
from tests.test_daily_rates import CBR_XML

TOKEN = "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ_abcdef"
OWNER_CHAT = 111
GOAL_TEXT = "/goal курс USD/RUB по вторникам"


class _Model:
    def model_available(self) -> bool:
        return False

    def chat(self, messages):
        return ""

    def close(self) -> None:
        pass


class GoalChatCycleTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "assistant.sqlite3"
        self.sent: list[tuple[int, str]] = []
        self.now = datetime(2026, 12, 21, 8, 59).astimezone()  # Monday, before the time

        patches = [
            mock.patch("app.api._fetch_cbr_rates", lambda url: CBR_XML),
            mock.patch("app.api._send_owner_telegram", lambda token, chat, text: self.sent.append((chat, text))),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _settings(self, *, telegram: bool) -> Settings:
        return replace(
            Settings.from_env(),
            search_provider_id="searxng",  # the fake provider is injected below; live search stays off
            database_path=self.db,
            local_files_root=self.root / "data" / "aic-files",
            telegram_bot_token=TOKEN if telegram else None,
            telegram_allowed_user_ids=frozenset({OWNER_CHAT}) if telegram else frozenset(),
            telegram_owner_user_ids=frozenset({OWNER_CHAT}) if telegram else frozenset(),
        )

    def _start(self, *, telegram: bool = True) -> tuple[TestClient, SQLiteStore]:
        """A fresh application on the same database: the same as a server restart."""

        store = SQLiteStore(self.db)
        store.initialize()
        app = create_app(
            self._settings(telegram=telegram), store, scheduled_model(), search_provider=FakeSearchProvider()
        )
        # Clock is the only thing swapped: the cycle, the policy and the API are real.
        app.state.work_cycle.clock = lambda: self.now
        client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
        return client, store

    def _at(self, day: int, hour: int, minute: int = 0) -> None:
        self.now = datetime(2026, 12, day, hour, minute).astimezone()

    @staticmethod
    def _tick(client: TestClient, steps: int = 5) -> None:
        response = client.post("/v1/work-cycle/tick", params={"max_steps": steps})
        assert response.status_code == 200, response.text

    @staticmethod
    def _awaiting_item(client: TestClient) -> dict:
        items = client.get("/v1/work-items", params={"origin": "aic", "status": "awaiting_approval"}).json()
        assert len(items) == 1, items
        return client.get(f"/v1/work-items/{items[0]['id']}").json()

    def _approve_send(self, client: TestClient, item_id: str) -> None:
        """A send after external text waits for a one-time owner approval (owner decision 2026-12-31)."""
        item = client.get(f"/v1/work-items/{item_id}").json()
        approvals = [a for a in item["pending_approvals"] if a["kind"] == "action"]
        self.assertEqual(len(approvals), 1)
        response = client.post(f"/v1/work-approvals/{approvals[0]['id']}/decision", json={"approve": True})
        self.assertEqual(response.status_code, 200, response.text)

    def _approve(self, client: TestClient, item: dict) -> None:
        approval_id = item["pending_approvals"][0]["id"]
        response = client.post(f"/v1/work-approvals/{approval_id}/decision", json={"approve": True})
        self.assertEqual(response.status_code, 200, response.text)

    def test_full_cycle_from_chat_to_one_message_on_tuesday(self) -> None:
        client, store = self._start()
        store.set_work_cycle_enabled(True)

        # 1. The owner types the goal in the chat. The reply says it waits for approval.
        reply = client.post("/v1/chat", json={"message": GOAL_TEXT})
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertIn("ждёт вашего решения", reply.json()["reply"])
        self.assertIn("Расписание: вт в 09:00", reply.json()["reply"])
        item = self._awaiting_item(client)
        self.assertEqual(item["approved_level"], 0)

        # 2. Nothing runs before approval, even on the right day and time.
        self._at(22, 9, 0)
        self._tick(client)
        self.assertEqual(self.sent, [])

        # 3. Owner approves through the API. Monday 09:00 is not a run day.
        self._approve(client, item)
        self._at(21, 9, 0)
        self._tick(client)
        self.assertEqual(self.sent, [])

        # 4. Tuesday 09:00: one message with the rate.
        self._at(22, 9, 0)
        self._tick(client)
        self.assertEqual(self.sent, [])  # the send waits: external text was read
        self._approve_send(client, item["id"])
        self._tick(client)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][0], OWNER_CHAT)
        self.assertTrue(self.sent[0][1].startswith("Задача ("), self.sent[0][1])  # owner format: «Задача (id): …»

        # 5. Same day again: no duplicate. Next Tuesday: runs again.
        self._at(22, 15, 0)
        self._tick(client)
        self.assertEqual(len(self.sent), 1)
        self._at(29, 9, 0)
        self._tick(client)
        self._approve_send(client, item["id"])
        self._tick(client)
        self.assertEqual(len(self.sent), 2)

        final = client.get(f"/v1/work-items/{item['id']}").json()
        self.assertEqual((final["status"], final["approved_level"]), ("active", 3))
        self.assertEqual(final["schedule_label"], "вт в 09:00")
        # Search, draft and send all ran in order (fake search provider, see template_fixtures).
        self.assertEqual([step["status"] for step in final["steps"]], ["done"] * 3)

    def test_restart_before_approval_keeps_the_task_waiting(self) -> None:
        client, store = self._start()
        store.set_work_cycle_enabled(True)
        client.post("/v1/chat", json={"message": GOAL_TEXT})
        item_id = self._awaiting_item(client)["id"]

        # The server restarts while the plan waits. A new application reads the same database.
        restarted, restarted_store = self._start()
        restarted_store.set_work_cycle_enabled(True)
        self._at(22, 9, 0)
        self._tick(restarted)
        self.assertEqual(self.sent, [])
        self.assertEqual(restarted.get(f"/v1/work-items/{item_id}").json()["status"], "awaiting_approval")

        # After the restart the owner can still approve; then the plan runs on schedule.
        self._approve(restarted, restarted.get(f"/v1/work-items/{item_id}").json())
        self._tick(restarted)
        self._approve_send(restarted, item_id)
        self._tick(restarted)
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(self.sent[0][1].startswith("Задача ("), self.sent[0][1])

    def test_chat_goal_without_telegram_gives_proposal_and_no_task(self) -> None:
        client, store = self._start(telegram=False)
        reply = client.post("/v1/chat", json={"message": GOAL_TEXT})
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertIn("не хватает блока", reply.json()["reply"])
        self.assertEqual(store.list_work_items(), [])
        self._at(22, 9, 0)
        self._tick(client)
        self.assertEqual(self.sent, [])

    def test_empty_goal_in_chat_shows_usage(self) -> None:
        client, store = self._start()
        reply = client.post("/v1/chat", json={"message": "/goal"})
        self.assertIn("Напишите цель", reply.json()["reply"])
        self.assertEqual(store.list_work_items(), [])

    def test_too_long_goal_in_chat_is_refused(self) -> None:
        client, store = self._start()
        reply = client.post("/v1/chat", json={"message": "/goal " + "а" * 500})
        self.assertIn("от 1 до 400", reply.json()["reply"])
        self.assertEqual(store.list_work_items(), [])


if __name__ == "__main__":
    unittest.main()
