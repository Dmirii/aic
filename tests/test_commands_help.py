"""/help and /help <команда>, the command list, and docs/commands.md (2026-12-28)."""

import unittest
from pathlib import Path

from app.commands import (
    CHANNEL_CHAT,
    CHANNEL_MAIL,
    CHANNEL_TELEGRAM,
    OWNER_ONLY_REPLY,
    UNKNOWN_COMMAND_REPLY,
    build_router,
    default_registry,
    render_commands_markdown,
)

ROOT = Path(__file__).resolve().parents[1]


class HelpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.router = build_router(None, None)

    def test_participant_list_hides_owner_only_commands(self) -> None:
        text = self.router.execute("/help", CHANNEL_TELEGRAM, is_owner=False)
        self.assertIn("/goal", text)
        self.assertIn("/help", text)
        self.assertNotIn("/approve", text)
        self.assertNotIn("/stop", text)

    def test_owner_list_shows_owner_commands(self) -> None:
        text = self.router.execute("/help", CHANNEL_TELEGRAM, is_owner=True)
        self.assertIn("/approve", text)
        self.assertIn("/stop", text)

    def test_detail_has_usage_example_and_who_can_use_it(self) -> None:
        text = self.router.execute("/help goal", CHANNEL_TELEGRAM, is_owner=False)
        self.assertIn("Как писать: /goal <цель>", text)
        self.assertIn("Пример: /goal", text)
        self.assertIn("Кто может: все участники канала", text)
        self.assertIn("Где работает:", text)

    def test_owner_only_detail_is_refused_for_participants(self) -> None:
        self.assertEqual(self.router.execute("/help approve", CHANNEL_MAIL, is_owner=False), OWNER_ONLY_REPLY)

    def test_owner_only_detail_for_owner_says_so(self) -> None:
        text = self.router.execute("/help approve", CHANNEL_TELEGRAM, is_owner=True)
        self.assertIn("Кто может: только владелец", text)

    def test_unknown_command_in_help_gets_the_fixed_answer(self) -> None:
        self.assertEqual(self.router.execute("/help nosuch", CHANNEL_CHAT, is_owner=True), UNKNOWN_COMMAND_REPLY)

    def test_describe_marks_owner_only_commands(self) -> None:
        rows = {row["name"]: row for row in self.router.describe(CHANNEL_CHAT, is_owner=True)}
        self.assertTrue(rows["stop"]["owner_only"])
        self.assertFalse(rows["goal"]["owner_only"])
        self.assertEqual(rows["goal"]["usage"], "/goal <цель>")

    def test_every_command_has_usage_and_example(self) -> None:
        for spec in default_registry().all_specs():
            with self.subTest(command=spec.name):
                self.assertTrue(spec.usage.startswith("/"), spec.usage)
                self.assertTrue(spec.example.startswith("/"), spec.example)


class CommandsDocTests(unittest.TestCase):
    def test_docs_file_matches_the_registry(self) -> None:
        expected = render_commands_markdown(default_registry())
        actual = (ROOT / "docs" / "commands.md").read_text(encoding="utf-8")
        self.assertEqual(
            actual,
            expected,
            "docs/commands.md is out of date: run `python -m app.commands` from the project root",
        )


if __name__ == "__main__":
    unittest.main()


class CommandApiTests(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile
        from dataclasses import replace

        from fastapi.testclient import TestClient

        from app.api import create_app
        from app.database import SQLiteStore
        from app.settings import Settings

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

        class _Model:
            def model_available(self) -> bool:
                return False

            def chat(self, messages):
                return ""

            def close(self) -> None:
                pass

        self.app = create_app(settings, store, _Model())
        self.client_factory = lambda: TestClient(self.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))

    def test_commands_endpoint_lists_the_chat_commands(self) -> None:
        with self.client_factory() as client:
            rows = client.get("/v1/commands", params={"channel": "chat"}).json()
            names = {row["name"] for row in rows}
            self.assertIn("goal", names)
            self.assertIn("help", names)
            self.assertIn("stop", names)
            self.assertEqual(client.get("/v1/commands", params={"channel": "nowhere"}).status_code, 422)
