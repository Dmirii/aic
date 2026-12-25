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
    def test_form_is_present_and_posts_to_goal_route(self) -> None:
        self.assertIn('id="goal-form"', HTML)
        self.assertIn('id="goal-text"', HTML)
        self.assertIn('maxlength="400"', HTML)
        self.assertIn("fetch('/v1/goals'", HTML)
        self.assertIn("goalResultText", HTML)

    def test_form_sits_above_the_task_wizard(self) -> None:
        self.assertLess(HTML.index('id="work-goal"'), HTML.index('id="work-wizard"'))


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
