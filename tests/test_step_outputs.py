"""Step outputs: a step names its result, a later step reads it as {name} or {name[field]}.

General mechanism for every template (joke, weather, events, rates). The search is faked, so nothing
reaches the internet or Telegram.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from app.artifacts import ArtifactStore
from app.connectors import ConnectorRegistry, TelegramOwnerConnector
from app.database import SQLiteStore
from app.goal_service import submit_goal
from tests.template_fixtures import PlanningModel
from app.task_templates import DEFAULT_TEMPLATES_DIR, load_templates
from app.work_cycle import WorkCycle, _memory_text

OWNER_CHAT = 111
GOAL = "каждую субботу в 9 утра пришли свежий анекдот в телеграм"
JOKE = "Почему программист ушёл с работы? Потому что не получил массив."


class FakeModel:
    """Writes the draft: the joke text comes from the step input, as a model would pick it."""

    def __init__(self) -> None:
        self.prompts: list[str] = []

    def chat(self, messages):
        self.prompts.append(messages[-1]["content"])
        return JOKE

    def model_available(self) -> bool:
        return True

    def close(self) -> None:
        pass


class PlaceholderTests(unittest.TestCase):
    def test_bare_name_reads_plain_text_result(self) -> None:
        memory = {"joke": {"value": {"text": "Анекдот"}}}
        self.assertEqual(_memory_text(memory, "{joke}"), "Анекдот")

    def test_bare_name_rejects_structured_result(self) -> None:
        memory = {"jokes_search": {"value": {"items": [1, 2]}}}
        with self.assertRaises(KeyError):
            _memory_text(memory, "{jokes_search}")

    def test_field_form_still_works(self) -> None:
        memory = {"usd_rub": {"value": {"rate_rub": 91.5}}}
        self.assertEqual(_memory_text(memory, "{usd_rub[rate_rub]}"), "91.5")

    def test_missing_name_raises(self) -> None:
        with self.assertRaises(KeyError):
            _memory_text({}, "{joke}")


class JokeTemplateEndToEndTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.store = SQLiteStore(root / "assistant.sqlite3")
        self.store.initialize()
        self.sent: list[tuple[int, str]] = []
        self.templates = load_templates(DEFAULT_TEMPLATES_DIR)
        self.registry = ConnectorRegistry()
        self.registry.register(
            TelegramOwnerConnector(lambda chat, text: self.sent.append((chat, text)), frozenset({OWNER_CHAT}), lambda: True)
        )
        self.search_queries: list[str] = []

        def fake_search(query: str, max_results: int) -> dict:
            self.search_queries.append(query)
            return {"items": [{"title": "Анекдот", "snippet": JOKE}], "connectors": []}

        self.registry.run_web_search = fake_search  # the only network-facing step is faked
        self.model = FakeModel()
        self.now = datetime(2026, 12, 21, 8, 0).astimezone()
        self.cycle = WorkCycle(
            self.store,
            self.model,
            connectors=self.registry,
            artifacts=ArtifactStore(self.store, root=root / "artifacts"),
            clock=lambda: self.now,
        )
        self.store.set_work_cycle_enabled(True)

    def _at(self, day: int, hour: int, minute: int = 0) -> None:
        self.now = datetime(2026, 12, day, hour, minute).astimezone()

    def test_goal_finds_jokes_writes_one_and_sends_it_on_saturday(self) -> None:
        model = PlanningModel({"template": "find_prepare_send", "time": "09:00", "weekdays": None, "topic": "свежие смешные анекдоты"}, inner=self.model)
        result = submit_goal(self.store, self.registry, self.templates, GOAL, model=model, gap_limit=5)
        self.assertEqual(result["status"], "awaiting_approval")
        item_id = result["work_item_id"]
        approval = self.store.get_work_item(item_id)["pending_approvals"][0]
        self.store.decide_owner_approval(approval["id"], True)

        # Friday 09:00 is not a run day.
        self._at(25, 9, 0)
        self.cycle.tick(5)
        self.assertEqual(self.sent, [])

        # Saturday 09:00: search and draft run; the send waits for its own one-time approval.
        self._at(26, 9, 0)
        self.cycle.tick(5)
        self.assertEqual(len(self.search_queries), 1)
        self.assertIn("анекдот", self.search_queries[0])  # the topic comes from the goal text (rules fallback)
        self.assertEqual(self.sent, [])
        send_approval = next(
            a for a in self.store.get_work_item(item_id)["pending_approvals"] if a["kind"] == "action"
        )
        self.store.decide_owner_approval(send_approval["id"], True)
        self.cycle.tick(5)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][0], OWNER_CHAT)
        self.assertIn(JOKE, self.sent[0][1])
        self.assertTrue(self.sent[0][1].startswith(f"Задача ({item_id[:8]}): "))

        memory = self.store.get_task_memory(item_id)
        self.assertIn("found", memory)
        self.assertEqual(memory["prepared"]["value"], {"text": JOKE})
        # The draft step read the search result as data (memory block in its prompt).
        self.assertTrue(any("память «found»" in prompt and JOKE in prompt for prompt in self.model.prompts))


if __name__ == "__main__":
    unittest.main()
