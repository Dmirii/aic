"""Shared path «читать → подготовить → отправить» (roadmap R2, step 2).

The model names a readable source and its parameters; the registry decides. Anything outside
the registry, a send chosen as a source, or an unknown parameter gives no plan.
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from app.artifacts import ArtifactStore
from app.connectors import CallableConnector, ConnectorRegistry, TelegramOwnerConnector, cbr_rates_connector
from app.database import SQLiteStore
from app.goal_planner import plan_goal, source_listing
from app.goal_service import submit_goal
from app.task_policy import Decision, TaskLevel, decide
from app.task_templates import DEFAULT_TEMPLATES_DIR, load_templates
from app.work_cycle import WorkCycle
from tests.template_fixtures import COURSE_CHOICE, PlanningModel, QuoteDrafter, course_model
from tests.test_daily_rates import CBR_XML

OWNER_CHAT = 111
GOAL = "курс USD/RUB по вторникам"


def _choice(**source) -> dict:
    return {**COURSE_CHOICE, "source": source or None}


class _RecordingModel(PlanningModel):
    """Answers the planning question and remembers the prompt it was given."""

    def __init__(self, choice: dict) -> None:
        super().__init__(choice, inner=QuoteDrafter())
        self.planning_prompt: list[dict] = []

    def chat(self, messages):
        if "Ты выбираешь один шаблон задачи" in messages[0]["content"]:
            self.planning_prompt = messages
        return super().chat(messages)


def _registry(*, telegram: bool = True, self_send: bool = True, sender=None) -> ConnectorRegistry:
    registry = ConnectorRegistry()
    registry.register(cbr_rates_connector(lambda url: CBR_XML))
    if telegram:
        registry.register(
            TelegramOwnerConnector(
                sender or (lambda chat, text: None), frozenset({OWNER_CHAT}), lambda: True, self_send_enabled=self_send
            )
        )
    return registry


class SourceCatalogueTests(unittest.TestCase):
    def test_readable_sources_list_actions_and_their_parameters(self) -> None:
        rows = {(r["connector_id"], r["action"]): r for r in _registry().read_sources()}
        self.assertIn(("cbr-rates", "rate"), rows)
        self.assertEqual(rows[("cbr-rates", "rate")]["role"], "read")
        self.assertIn("currency", rows[("cbr-rates", "rate")]["params"])

    def test_channels_and_sends_are_never_sources(self) -> None:
        registry = _registry()
        self.assertFalse(any(r["connector_id"] == "telegram-owner" for r in registry.read_sources()))
        self.assertIsNone(registry.source_params("telegram-owner", "send"))

    def test_unavailable_connector_is_not_offered(self) -> None:
        registry = ConnectorRegistry()
        registry.register(
            CallableConnector(
                "cbr-rates",
                "Курсы ЦБ РФ",
                "source",
                {"rate": lambda params: {}},
                lambda: False,
                param_hints={"rate": {"currency": "код валюты"}},
            )
        )
        self.assertEqual(registry.read_sources(), [])

    def test_source_listing_gives_the_model_names_and_hints_only(self) -> None:
        text = source_listing(_registry().read_sources())
        self.assertIn("cbr-rates", text)
        self.assertIn("currency", text)
        self.assertNotIn("telegram", text.lower())
        self.assertEqual(source_listing([]), "Источники: нет доступных.")


class SourceChoiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.templates = load_templates(DEFAULT_TEMPLATES_DIR)

    def _plan(self, source: dict | None, registry: ConnectorRegistry | None = None):
        return plan_goal(GOAL, self.templates, PlanningModel(_choice(**(source or {}))) if source else PlanningModel({**COURSE_CHOICE, "source": None}), registry=registry or _registry())

    def test_checked_source_fills_the_reading_step(self) -> None:
        plan = self._plan({"connector_id": "cbr-rates", "action": "rate", "params": {"currency": "USD"}})
        self.assertIsNotNone(plan)
        self.assertEqual(plan.source_choice["connector_id"], "cbr-rates")
        from app.goal_planner import check_plan

        steps, missing, _level = check_plan(plan, _registry())
        self.assertEqual(missing, [])
        read = steps[0]["params"]
        self.assertEqual((read["connector_id"], read["action"], read["currency"], read["role"]), ("cbr-rates", "rate", "USD", "read"))
        self.assertEqual(read["output"], "fetched")
        self.assertEqual(steps[2]["params"]["role"], "send")  # the send stays a send, under the policy

    def test_refused_sources_give_no_plan(self) -> None:
        cases = {
            "unknown connector": {"connector_id": "nope", "action": "rate", "params": {"currency": "USD"}},
            "send chosen as source": {"connector_id": "telegram-owner", "action": "send", "params": {}},
            "parameter not in the hints": {"connector_id": "cbr-rates", "action": "rate", "params": {"currency": "USD", "output": "x"}},
            "bad currency value": {"connector_id": "cbr-rates", "action": "rate", "params": {"currency": "US1"}},
            "missing required value": {"connector_id": "cbr-rates", "action": "rate", "params": {}},
            "bool instead of text": {"connector_id": "cbr-rates", "action": "rate", "params": {"currency": True}},
            "too many parameters": {"connector_id": "cbr-rates", "action": "rate", "params": {f"p{i}": "x" for i in range(6)}},
        }
        for name, source in cases.items():
            with self.subTest(case=name):
                self.assertIsNone(self._plan(source))

    def test_template_that_reads_a_source_needs_one(self) -> None:
        plan = plan_goal(GOAL, self.templates, PlanningModel({**COURSE_CHOICE, "source": None}), registry=_registry())
        self.assertIsNone(plan)

    def test_without_registry_no_source_is_accepted(self) -> None:
        plan = plan_goal(GOAL, self.templates, PlanningModel(COURSE_CHOICE))
        self.assertIsNone(plan)

    def test_template_without_source_ignores_a_source_choice(self) -> None:
        choice = {"template": "find_prepare_send", "time": None, "weekdays": None, "topic": "курс", "source": {"connector_id": "nope", "action": "x", "params": {}}}
        plan = plan_goal("найди и пришли курс", self.templates, PlanningModel(choice), registry=_registry())
        self.assertIsNotNone(plan)
        self.assertIsNone(plan.source_choice)

    def test_model_gets_the_source_list_and_the_goal_as_data(self) -> None:
        model = _RecordingModel(_choice(connector_id="cbr-rates", action="rate", params={"currency": "USD"}))
        plan_goal(GOAL, self.templates, model, registry=_registry())
        user = model.planning_prompt[1]["content"]
        self.assertIn("cbr-rates", user)
        self.assertIn("Цель (данные): курс USD/RUB по вторникам", user)


class PolicyForSendTests(unittest.TestCase):
    def test_send_to_self_needs_only_draft_scope_when_the_setting_is_on(self) -> None:
        self.assertIs(decide("connector.call", TaskLevel.DRAFT, owner_self_send=True, role="send"), Decision.ALLOW)

    def test_send_without_the_setting_needs_a_step_approval(self) -> None:
        self.assertIs(
            decide("connector.call", TaskLevel.CONFIRMED_ACTION, owner_self_send=False, role="send"), Decision.OWNER_APPROVAL
        )

    def test_read_runs_inside_the_approved_scope(self) -> None:
        self.assertIs(decide("connector.call", TaskLevel.CONFIRMED_ACTION, role="read"), Decision.ALLOW)
        self.assertIs(decide("connector.call", 0, role="read"), Decision.OWNER_APPROVAL)


class SharedPathEndToEndTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = SQLiteStore(self.root / "assistant.sqlite3")
        self.store.initialize()
        self.templates = load_templates(DEFAULT_TEMPLATES_DIR)
        self.sent: list[tuple[int, str]] = []
        self.now = datetime(2026, 12, 21, 8, 59).astimezone()

    def _cycle(self, registry: ConnectorRegistry) -> WorkCycle:
        cycle = WorkCycle(
            self.store,
            course_model(),
            connectors=registry,
            artifacts=ArtifactStore(self.store, root=self.root / "artifacts"),
            clock=lambda: self.now,
        )
        self.store.set_work_cycle_enabled(True)
        return cycle

    def _registry(self, self_send: bool) -> ConnectorRegistry:
        return _registry(self_send=self_send, sender=lambda chat, text: self.sent.append((chat, text)))

    def test_one_message_with_the_fetched_rate_on_schedule(self) -> None:
        registry = self._registry(self_send=True)
        result = submit_goal(self.store, registry, self.templates, GOAL, model=course_model(), gap_limit=5)
        self.assertEqual(result["status"], "awaiting_approval")
        item_id = result["work_item_id"]
        self.store.decide_owner_approval(self.store.get_work_item(item_id)["pending_approvals"][0]["id"], True)
        cycle = self._cycle(registry)
        self.now = datetime(2026, 12, 22, 9, 0).astimezone()  # Tuesday 09:00
        cycle.tick(5)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][0], OWNER_CHAT)
        self.assertIn("Курс USD/RUB: 82.7624", self.sent[0][1])
        self.assertTrue(self.sent[0][1].startswith(f"Задача ({item_id[:8]}): "))

    def test_send_waits_for_a_step_approval_when_self_send_is_off(self) -> None:
        registry = self._registry(self_send=False)
        result = submit_goal(self.store, registry, self.templates, GOAL, model=course_model(), gap_limit=5)
        item_id = result["work_item_id"]
        self.store.decide_owner_approval(self.store.get_work_item(item_id)["pending_approvals"][0]["id"], True)
        cycle = self._cycle(registry)
        self.now = datetime(2026, 12, 22, 9, 0).astimezone()
        cycle.tick(5)
        self.assertEqual(self.sent, [])
        steps = {step["action_kind"] + ":" + step["title"]: step["status"] for step in self.store.get_work_item(item_id)["steps"]}
        self.assertEqual(steps["connector.call:Отправить владельцу в Telegram (по одобрению)"], "awaiting_approval")


if __name__ == "__main__":
    unittest.main()
