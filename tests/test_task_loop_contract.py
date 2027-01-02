"""Review 2 Jan 2027, defects 1 and 2: the loop instruction names every field the code reads; a plain reply opens no task."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app import task_agent
from app.artifacts import ArtifactStore
from app.connectors import ConnectorRegistry
from app.database import SQLiteStore
from app.task_agent import run_chat_turn
from app.tool_registry import PROPOSABLE_TOOLS
from app.work_cycle import WorkCycle
from tests.test_chat_task_loop import DONE, SequenceModel

# Every key that the loop reads from the model's JSON must be named in the instruction.
FIELDS_READ_BY_CODE = ("tool", "arguments", "done", "answer", "goal_met", "missing")


class LoopContractTests(unittest.TestCase):
    def test_instruction_names_every_field_the_code_reads(self) -> None:
        for field in FIELDS_READ_BY_CODE:
            with self.subTest(field=field):
                self.assertIn(f'"{field}"', task_agent._system_prompt(ConnectorRegistry()))

    def test_instruction_lists_each_tool_with_its_arguments(self) -> None:
        prompt = task_agent._system_prompt(ConnectorRegistry())
        for name, spec in PROPOSABLE_TOOLS.items():
            with self.subTest(tool=name):
                self.assertIn(f"- {name}:", prompt)
                for arg in spec.arguments:
                    self.assertIn(arg, prompt)

    def test_trusted_programs_are_named_by_id_only_never_by_path(self) -> None:
        connectors = ConnectorRegistry()
        connectors.trusted_apps = {"py": "C:/Python/python.exe"}
        prompt = task_agent._system_prompt(connectors)
        self.assertIn("py", prompt)
        self.assertNotIn("C:/Python", prompt)
        self.assertIn("Доверенных программ нет", task_agent._system_prompt(ConnectorRegistry()))

    def test_done_answer_and_verdict_read_the_named_fields(self) -> None:
        raw = '{"done": true, "answer": "Готово.", "goal_met": false, "missing": "нет таблицы"}'
        self.assertEqual(task_agent._done_answer(raw), "Готово.")
        self.assertEqual(task_agent._goal_verdict(raw), (False, "нет таблицы"))


class PlainReplyTests(unittest.TestCase):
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

    def test_plain_text_reply_is_an_answer_and_opens_no_task(self) -> None:
        model = SequenceModel("Привет! Чем помочь?")
        result = run_chat_turn(self.store, self.connectors, model, self._cycle(model), "Привет")
        self.assertEqual(result["outcome"], "done")
        self.assertEqual(result["answer"], "Привет! Чем помочь?")
        self.assertEqual(self.store.list_work_items(), [])

    def test_malformed_tool_call_is_still_refused_and_opens_no_task(self) -> None:
        model = SequenceModel('{"tool": "нет такого", "arguments": {')
        result = run_chat_turn(self.store, self.connectors, model, self._cycle(model), "сделай что-нибудь")
        self.assertEqual(result["outcome"], "refused")
        self.assertEqual(self.store.list_work_items(), [])


if __name__ == "__main__":
    unittest.main()
