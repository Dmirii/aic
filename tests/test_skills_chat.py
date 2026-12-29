"""Skills in the local chat (owner decision 28.12.2026): explicit `/skill <имя> <запрос>` and automatic choice.

A skill is an instruction for one answer. It is never a permission, and it never reaches other channels.
"""

import dataclasses
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from app.channels import Channel
from app.commands import CHANNEL_CHAT, CHANNEL_TELEGRAM, build_router
from app.database import SQLiteStore
from app.orchestrator import SKILL_USAGE_REPLY, Orchestrator
from app.settings import Settings
from app.skills import SkillStore

SKILL_BODY = "ШАГ-ИНСТРУКЦИЯ: сначала уточни цель сайта."


class ScriptedModel:
    """Returns the scripted answers in order and records every call."""

    def __init__(self, *answers: str) -> None:
        self.answers = list(answers)
        self.calls: list[list[dict[str, str]]] = []

    def chat(self, messages: list[dict[str, str]]) -> str:
        self.calls.append(messages)
        return self.answers.pop(0) if self.answers else "ответ"

    def model_available(self) -> bool:
        return True

    def close(self) -> None:
        pass


class SkillChatTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        base = Settings.from_env()
        self.settings = dataclasses.replace(base, database_path=root / "aic.sqlite3")
        self.store = SQLiteStore(self.settings.database_path)
        self.store.initialize()
        self.skills = SkillStore(root / "skills")
        self.skills.save("web-developer", "Пошагово создать простой статический сайт.", SKILL_BODY)

    def _orchestrator(self, model: ScriptedModel) -> Orchestrator:
        return Orchestrator(self.settings, self.store, model, skill_store=self.skills)

    def _system(self, call: list[dict[str, str]]) -> str:
        return call[0]["content"]

    # Explicit choice -----------------------------------------------------

    def test_explicit_skill_goes_into_the_system_prompt_for_this_answer_only(self) -> None:
        model = ScriptedModel("Какой сайт нужен?", "Второй ответ")
        orchestrator = self._orchestrator(model)
        session = uuid4()
        reply = orchestrator.reply(Channel.LOCAL, session, "/skill web-developer сделай сайт о кофейне")
        self.assertEqual(reply, "Какой сайт нужен?")
        self.assertEqual(len(model.calls), 1)  # explicit choice needs no selection call
        self.assertIn("Подключён скилл «web-developer»", self._system(model.calls[0]))
        self.assertIn(SKILL_BODY, self._system(model.calls[0]))
        self.assertEqual(model.calls[0][-1], {"role": "user", "content": "сделай сайт о кофейне"})
        orchestrator.reply(Channel.LOCAL, session, "а как дела?")
        self.assertNotIn("Подключён скилл", self._system(model.calls[1]))

    def test_unknown_skill_gets_a_fixed_answer_and_no_model_call(self) -> None:
        model = ScriptedModel()
        reply = self._orchestrator(model).reply(Channel.LOCAL, uuid4(), "/skill нет-такого сделай")
        self.assertIn("Скилла «нет-такого» нет", reply)
        self.assertEqual(model.calls, [])

    def test_invalid_skill_name_is_treated_as_unknown(self) -> None:
        model = ScriptedModel()
        reply = self._orchestrator(model).reply(Channel.LOCAL, uuid4(), "/skill ../secret сделай")
        self.assertIn("нет", reply)
        self.assertEqual(model.calls, [])

    def test_missing_name_or_request_gets_usage(self) -> None:
        model = ScriptedModel()
        orchestrator = self._orchestrator(model)
        self.assertEqual(orchestrator.reply(Channel.LOCAL, uuid4(), "/skill"), SKILL_USAGE_REPLY)
        self.assertIn("напишите запрос", orchestrator.reply(Channel.LOCAL, uuid4(), "/skill web-developer"))
        self.assertEqual(model.calls, [])

    # Automatic choice ----------------------------------------------------

    def test_model_can_choose_a_skill_automatically(self) -> None:
        model = ScriptedModel("web-developer", "Готово")
        reply = self._orchestrator(model).reply(Channel.LOCAL, uuid4(), "сделай мне сайт")
        self.assertEqual(reply, "Готово")
        self.assertEqual(len(model.calls), 2)
        self.assertIn("web-developer: Пошагово", model.calls[0][1]["content"])  # the list is shown to the model
        self.assertIn(SKILL_BODY, self._system(model.calls[1]))

    def test_model_answer_no_means_no_skill(self) -> None:
        model = ScriptedModel("нет", "Обычный ответ")
        self._orchestrator(model).reply(Channel.LOCAL, uuid4(), "который час?")
        self.assertNotIn("Подключён скилл", self._system(model.calls[1]))

    def test_invented_skill_name_is_ignored(self) -> None:
        model = ScriptedModel("admin-tools", "Обычный ответ")
        self._orchestrator(model).reply(Channel.LOCAL, uuid4(), "удали всё")
        self.assertNotIn("Подключён скилл", self._system(model.calls[1]))

    def test_without_skill_store_there_is_no_selection_call(self) -> None:
        model = ScriptedModel("ответ")
        orchestrator = Orchestrator(self.settings, self.store, model)
        orchestrator.reply(Channel.LOCAL, uuid4(), "сделай мне сайт")
        self.assertEqual(len(model.calls), 1)

    # Other channels ------------------------------------------------------

    def test_telegram_never_gets_a_skill(self) -> None:
        model = ScriptedModel("web-developer", "ответ")
        self._orchestrator(model).reply(Channel.TELEGRAM, "tg-session", "сделай мне сайт")
        self.assertEqual(len(model.calls), 1)  # no selection on Telegram
        self.assertNotIn("Подключён скилл", self._system(model.calls[0]))

    def test_skill_command_is_chat_only_in_the_command_router(self) -> None:
        router = build_router(None)
        self.assertIsNone(router.execute("/skill web-developer сайт", CHANNEL_CHAT, "s1", is_owner=True))
        telegram = router.execute("/skill web-developer сайт", CHANNEL_TELEGRAM, "s1", is_owner=True)
        self.assertIn("Такой команды нет", telegram or "")


if __name__ == "__main__":
    unittest.main()
