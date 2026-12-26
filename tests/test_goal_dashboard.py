"""Dashboard form for `/goal` and the HTTP route behind it."""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from fastapi.testclient import TestClient

from app.api import create_app
from app.database import SQLiteStore
from app.settings import PROJECT_ROOT, Settings

HTML = (PROJECT_ROOT / "web" / "local-dashboard.html").read_text(encoding="utf-8")


class _Model:
    def model_available(self) -> bool:
        return False

    def chat(self, messages):
        return ""

    def close(self) -> None:
        pass


class GoalDashboardFormTests(unittest.TestCase):
    def test_tasks_block_has_no_duplicate_goal_form(self) -> None:
        # /goal is entered in chat or Telegram/mail; the tasks block only shows and approves.
        self.assertNotIn('id="goal-form"', HTML)
        self.assertNotIn('id="work-goal"', HTML)
        self.assertNotIn("fetch('/v1/goals'", HTML)

    def test_new_task_wizard_is_the_first_row_of_the_task_list(self) -> None:
        list_at = HTML.index('id="work-items-list"')
        wizard_at = HTML.index('id="work-wizard"')
        rows_at = HTML.index('id="work-items-rows"')
        self.assertLess(list_at, wizard_at)
        self.assertLess(wizard_at, rows_at)
        self.assertIn('+ Новая задача', HTML[wizard_at:rows_at])


class GoalRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        settings = replace(
            Settings.from_env(),
            database_path=root / "assistant.sqlite3",
            local_files_root=root / "data" / "aic-files",
            telegram_bot_token=None,
            telegram_allowed_user_ids=frozenset(),
        )
        store = SQLiteStore(settings.database_path)
        store.initialize()
        self.app = create_app(settings, store, _Model())

    def _client(self) -> TestClient:
        return TestClient(self.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))

    def test_goal_without_blocks_returns_proposal(self) -> None:
        # No Telegram in this test, so the USD/RUB plan has a missing block: a proposal, not a task.
        with self._client() as client:
            response = client.post("/v1/goals", json={"goal": "курс USD/RUB по вторникам"})
        self.assertEqual(response.status_code, 201)
        body = response.json()
        self.assertEqual(body["status"], "proposal")
        self.assertTrue(body["missing"])

    def test_invalid_body_is_rejected(self) -> None:
        with self._client() as client:
            response = client.post("/v1/goals", json={"goal": "x", "extra": 1})
        self.assertEqual(response.status_code, 422)


if __name__ == "__main__":
    unittest.main()
