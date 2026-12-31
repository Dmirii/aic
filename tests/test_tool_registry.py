"""Model proposals become planned steps through the same checks as any step (stage 2, item 5)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.connectors import ConnectorRegistry
from app.database import SQLiteStore
from app.tool_call import ToolCallError
from app.tool_registry import PROPOSABLE_TOOLS, propose_step


class ProposeStepTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = SQLiteStore(Path(self._tmp.name) / "assistant.sqlite3")
        self.store.initialize()
        self.connectors = ConnectorRegistry()
        self.item = self.store.create_work_item("Тест", "Цель", origin="user", requested_level=2, step_budget=5)

    def test_a_valid_search_becomes_a_pending_step_with_checked_parameters(self) -> None:
        step = propose_step(
            self.store, self.connectors, self.item["id"],
            '{"tool": "web.search", "arguments": {"query": "курс USD", "max_results": 3}}',
        )
        self.assertEqual(step["action_kind"], "web.search")
        self.assertEqual(step["status"], "pending")
        steps = self.store.get_work_item(self.item["id"])["steps"]
        self.assertEqual(len(steps), 1)

    def test_a_send_is_never_proposable(self) -> None:
        self.assertNotIn("external.send_message", PROPOSABLE_TOOLS)
        self.assertNotIn("connector.call", PROPOSABLE_TOOLS)
        with self.assertRaises(ToolCallError) as caught:
            propose_step(self.store, self.connectors, self.item["id"],
                         '{"tool": "external.send_message", "arguments": {"chat_id": 1, "template": "x"}}')
        self.assertEqual(caught.exception.code, "unknown_tool")
        self.assertEqual(self.store.get_work_item(self.item["id"])["steps"], [])

    def test_a_refused_answer_creates_no_step(self) -> None:
        with self.assertRaises(ToolCallError):
            propose_step(self.store, self.connectors, self.item["id"], "Я думаю, стоит поискать курс.")
        with self.assertRaises(ToolCallError) as caught:
            propose_step(self.store, self.connectors, self.item["id"],
                         '{"tool": "web.search", "arguments": {"query": "x", "max_results": 999}}')
        self.assertEqual(caught.exception.code, "bad_arguments")
        self.assertEqual(self.store.get_work_item(self.item["id"])["steps"], [])


if __name__ == "__main__":
    unittest.main()
