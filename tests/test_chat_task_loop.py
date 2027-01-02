"""Autonomy in local chat: the model plans steps inside one task; the reply carries what they found."""

from __future__ import annotations

import dataclasses
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from app.artifacts import ArtifactStore
from app.channels import Channel
from app.connectors import ConnectorRegistry
from app.database import SQLiteStore
from app.orchestrator import Orchestrator
from app.settings import Settings
from app.task_agent import chat_turn_block, run_chat_turn
from app.work_cycle import WorkCycle


class SequenceModel:
    def __init__(self, *answers: str) -> None:
        self.answers = list(answers)
        self.calls: list[list[dict]] = []

    def chat(self, messages):
        self.calls.append(messages)
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]

    def model_available(self) -> bool:
        return True

    def close(self) -> None:
        pass


DRAFT = '{"tool": "draft.write_internal", "arguments": {}}'
DONE = '{"done": true, "answer": "Готово.", "goal_met": true}'


class ChatTaskLoopTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = SQLiteStore(Path(tmp.name) / "assistant.sqlite3")
        self.store.initialize()
        self.store.set_work_cycle_enabled(True)
        self.connectors = ConnectorRegistry()
        self.root = Path(tmp.name)

    def _cycle(self, model) -> WorkCycle:
        return WorkCycle(self.store, model, connectors=self.connectors,
                         artifacts=ArtifactStore(self.store, root=self.root / "artifacts"))

    def test_plain_question_opens_no_task(self) -> None:
        model = SequenceModel(DONE)
        result = run_chat_turn(self.store, self.connectors, model, self._cycle(model), "Сколько будет два плюс два?")
        self.assertEqual((result["outcome"], result["observations"]), ("done", None))
        self.assertIsNone(chat_turn_block(result))
        self.assertEqual(self.store.list_work_items(), [])

    def test_steps_run_and_the_reply_gets_their_results(self) -> None:
        model = SequenceModel(DRAFT, "Черновик заметок.", DONE)
        result = run_chat_turn(self.store, self.connectors, model, self._cycle(model), "Подготовь заметки")
        self.assertEqual(result["outcome"], "done")
        self.assertIn("Черновик заметок.", result["observations"])
        block = chat_turn_block(result)
        self.assertIn("Черновик заметок.", block)
        self.assertIn("данные", block)

    def test_unfinished_loop_tells_the_reply_so(self) -> None:
        report = "Цель: x\nЗадача не завершена: достигнут лимит шагов."
        block = chat_turn_block({"outcome": "limit", "observations": None, "executed": 1, "report": report})
        self.assertIn("лимит шагов", block)
        self.assertIn("Скажи владельцу честно", block)

    def test_orchestrator_puts_the_block_into_the_system_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Settings.from_env()
            settings = dataclasses.replace(base, database_path=Path(tmp) / "aic.sqlite3")
            store = SQLiteStore(settings.database_path)
            store.initialize()
            model = SequenceModel("Ответ.")
            orchestrator = Orchestrator(settings, store, model)
            orchestrator.task_loop = lambda text: {"outcome": "done", "observations": "- Черновик: текст", "executed": 1}
            orchestrator.reply(Channel.LOCAL, uuid4(), "Подготовь заметки")
            self.assertIn("Черновик: текст", model.calls[-1][0]["content"])

    def test_loop_failure_does_not_break_chat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Settings.from_env()
            settings = dataclasses.replace(base, database_path=Path(tmp) / "aic.sqlite3")
            store = SQLiteStore(settings.database_path)
            store.initialize()
            orchestrator = Orchestrator(settings, store, SequenceModel("Ответ."))

            def broken(text):
                raise RuntimeError("boom")

            orchestrator.task_loop = broken
            self.assertEqual(orchestrator.reply(Channel.LOCAL, uuid4(), "Привет"), "Ответ.")


if __name__ == "__main__":
    unittest.main()
