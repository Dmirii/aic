"""Shared template `find_prepare_send`, planner topic, graph links, and send approval (2026-12-28).

The search is faked; nothing leaves the sandbox.
"""

import json
import tempfile
import unittest
from pathlib import Path

from app.connectors import ConnectorRegistry
from tests.template_fixtures import PlanningModel, fixture_templates
from app.goal_planner import _validated_model_choice, _fill_topic, plan_goal
from app.task_policy import Decision, decide
from app.task_templates import DEFAULT_TEMPLATES_DIR, TaskTemplate, _parse_template, load_templates


class TemplateFileTests(unittest.TestCase):
    def test_joke_template_is_replaced_by_the_shared_one(self) -> None:
        templates = load_templates(DEFAULT_TEMPLATES_DIR)
        self.assertNotIn("joke_owner", templates)
        self.assertIn("find_prepare_send", templates)
        template = templates["find_prepare_send"]
        self.assertTrue(template.generic)
        self.assertIsNone(template.default_topic)
        self.assertEqual([s.action_kind for s in template.steps], ["web.search", "draft.write_internal", "connector.call"])

    def test_shared_template_names_no_topic(self) -> None:
        # The shared shape must not be about one subject: no topic words in the file.
        text = (DEFAULT_TEMPLATES_DIR / "find_prepare_send.json").read_text(encoding="utf-8").lower()
        for word in ("анекдот", "шутк", "погод", "курс", "афиш"):
            self.assertNotIn(word, text)

    def test_default_topic_must_not_contain_braces(self) -> None:
        data = json.loads((DEFAULT_TEMPLATES_DIR / "find_prepare_send.json").read_text(encoding="utf-8"))
        data["default_topic"] = "{evil}"
        with self.assertRaises(ValueError):
            _parse_template(data, "test.json")


class PolicyRoleTests(unittest.TestCase):
    def test_reads_and_searches_need_no_step_approval(self) -> None:
        for role in ("read", "search"):
            with self.subTest(role=role):
                self.assertIs(decide("connector.call", 2, role=role), Decision.ALLOW)

    def test_send_needs_one_time_approval(self) -> None:
        self.assertIs(decide("connector.call", 2, role="send"), Decision.OWNER_APPROVAL)
        self.assertIs(decide("connector.call", 2, action_approved=True, role="send"), Decision.ALLOW)

    def test_unknown_role_is_treated_as_send(self) -> None:
        self.assertIs(decide("connector.call", 2), Decision.OWNER_APPROVAL)

    def test_reads_still_need_the_task_scope(self) -> None:
        self.assertIs(decide("connector.call", 0, role="read"), Decision.OWNER_APPROVAL)


class StepRoleStoredTests(unittest.TestCase):
    def test_check_step_stores_the_role_with_the_send_step(self) -> None:
        from app.connectors import TelegramOwnerConnector

        registry = ConnectorRegistry()
        registry.register(TelegramOwnerConnector(lambda chat, text: None, frozenset({42}), lambda: True))
        canonical = registry.check_step(
            "connector.call", {"connector_id": "telegram-owner", "action": "send", "chat_id": 42, "template": "привет"}
        )
        self.assertEqual(canonical["role"], "send")


class PlannerTopicTests(unittest.TestCase):
    def setUp(self) -> None:
        self.templates = load_templates(DEFAULT_TEMPLATES_DIR)

    def test_model_topic_is_used(self) -> None:
        choice = _validated_model_choice(
            {"template": "find_prepare_send", "topic": "свежие анекдоты про котов"}, self.templates
        )
        self.assertEqual(choice["topic"], "свежие анекдоты про котов")

    def test_bad_topic_is_dropped_not_inserted(self) -> None:
        for bad in ("{evil}", "x" * 121, 42, "   "):
            with self.subTest(topic=bad):
                choice = _validated_model_choice({"template": "find_prepare_send", "topic": bad}, self.templates)
                self.assertIsNone(choice["topic"])

    def test_no_model_means_no_plan(self) -> None:
        # Owner decision 28.12.2026: AIC works through the model; without it there is no plan.
        self.assertIsNone(plan_goal("найди и пришли владельцу новости про погоду", self.templates, model=None))

    def test_model_without_topic_falls_back_to_the_goal_text(self) -> None:
        model = PlanningModel({"template": "find_prepare_send", "topic": None})
        plan = plan_goal("найди и пришли владельцу новости про погоду", self.templates, model)
        self.assertEqual(plan.topic, "найди и пришли владельцу новости про погоду")

    def test_fill_topic_only_touches_the_token(self) -> None:
        filled = _fill_topic({"query": "{goal_topic}", "max_results": 5}, "котики")
        self.assertEqual(filled, {"query": "котики", "max_results": 5})


class GraphLinkTests(unittest.TestCase):
    """A link to a result that no earlier step produces makes the plan a gap, not a task."""

    def _template(self, steps: list[dict]) -> TaskTemplate:
        return _parse_template(
            {"id": "graph_probe", "title": "Проверка", "keywords": ["проверка графа"], "steps": steps},
            "graph_probe.json",
        )

    def test_unknown_reference_is_reported_as_missing(self) -> None:
        from app.goal_planner import GoalPlan, check_plan

        template = self._template(
            [
                {"title": "Отправить", "action_kind": "draft.write_internal", "params": {"output": "a"}},
                {"title": "Ссылка", "action_kind": "draft.write_internal", "params": {"output": "b"}},
                {
                    "title": "Отправить текст",
                    "action_kind": "connector.call",
                    "params": {"connector_id": "telegram-owner", "action": "send", "chat_id": "owner", "template": "{nope}"},
                },
            ]
        )
        plan = GoalPlan(template=template, time=None, weekdays=None, source="model", topic=None)
        registry = _FakeRegistry()
        _steps, missing, _level = check_plan(plan, registry)
        self.assertTrue(any("«nope»" in message for message in missing), missing)

    def test_reference_to_an_earlier_output_passes(self) -> None:
        from app.goal_planner import GoalPlan, check_plan

        template = self._template(
            [
                {"title": "Подготовить", "action_kind": "draft.write_internal", "params": {"output": "prepared"}},
                {
                    "title": "Отправить текст",
                    "action_kind": "connector.call",
                    "params": {"connector_id": "telegram-owner", "action": "send", "chat_id": "owner", "template": "{prepared}"},
                },
            ]
        )
        plan = GoalPlan(template=template, time=None, weekdays=None, source="model", topic=None)
        _steps, missing, _level = check_plan(plan, _FakeRegistry())
        self.assertEqual(missing, [])


class _FakeRegistry:
    """Minimal registry: every block is available and steps pass through unchanged."""

    def is_available(self, connector_id: str) -> bool:
        return True

    def owner_chat_id(self, connector_id: str) -> str:
        return "1"

    def check_step(self, action_kind: str, params: dict) -> dict:
        return dict(params)


if __name__ == "__main__":
    unittest.main()
