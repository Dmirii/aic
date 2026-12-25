from __future__ import annotations

import dataclasses
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock
from uuid import uuid4

from app.channels import Channel
from app.database import SQLiteStore
from app.orchestrator import Orchestrator
from app.settings import Settings


class FakeModel:
    def __init__(self) -> None:
        self.calls: list[list[dict[str, str]]] = []

    def chat(self, messages: list[dict[str, str]]) -> str:
        self.calls.append(messages)
        return "ok"

    def model_available(self) -> bool:
        return True

    def close(self) -> None:
        pass


class AssistantNameTests(unittest.TestCase):
    def test_default_name_is_aic(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AIC_ASSISTANT_NAME", None)
            self.assertEqual(Settings.from_env().assistant_name, "Айк")

    def test_default_prompt_states_latin_spelling(self) -> None:
        with TemporaryDirectory() as tmp:
            base = Settings.from_env()
            settings = dataclasses.replace(base, database_path=Path(tmp) / "aic.sqlite3", assistant_name="Айк")
            store = SQLiteStore(settings.database_path)
            store.initialize()
            orchestrator = Orchestrator(settings, store, FakeModel())
            prefix = orchestrator._identity_prefix()
            self.assertTrue(prefix.startswith("Тебя зовут Айк. По-английски твоё имя пишется AIC."), prefix[:90])

    def test_custom_name_is_read_from_env(self) -> None:
        with mock.patch.dict(os.environ, {"AIC_ASSISTANT_NAME": "Тимофей"}, clear=False):
            self.assertEqual(Settings.from_env().assistant_name, "Тимофей")

    def test_invalid_names_are_rejected(self) -> None:
        for bad in ("A" * 41, "Имя\nновая строка", "{name}", "_скрытый", "a'b"):
            with self.subTest(name=bad), mock.patch.dict(os.environ, {"AIC_ASSISTANT_NAME": bad}, clear=False):
                with self.assertRaises(ValueError):
                    Settings.from_env()

    def test_name_is_present_in_every_channel_prompt(self) -> None:
        with TemporaryDirectory() as tmp:
            base = Settings.from_env()
            settings = dataclasses.replace(
                base, database_path=Path(tmp) / "aic.sqlite3", assistant_name="Тимофей"
            )
            store = SQLiteStore(settings.database_path)
            store.initialize()
            model = FakeModel()
            orchestrator = Orchestrator(settings, store, model)
            orchestrator.reply(Channel.LOCAL, uuid4(), "Привет")
            orchestrator.reply(Channel.TELEGRAM, "tg-session", "Привет")
            orchestrator.reply(Channel.MAILRU, "mail-session", "Привет")
            prompts = [call[0]["content"] for call in model.calls]
            self.assertEqual(len(prompts), 3)
            for prompt in prompts:
                self.assertTrue(prompt.startswith("Тебя зовут Тимофей."), prompt[:80])
                self.assertIn("Роль: помогаешь", prompt)
                self.assertIn("Общие правила:", prompt)
                self.assertIn("Ты Тимофей", prompt)


if __name__ == "__main__":
    unittest.main()
