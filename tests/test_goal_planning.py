"""Phase 4: `/goal` hybrid planning. Templates set the plan; the model only chooses; code checks."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from app.connectors import ConnectorRegistry, TelegramOwnerConnector, cbr_rates_connector
from app.database import SQLiteStore
from app.goal_planner import plan_goal
from app.goal_service import submit_goal
from tests.template_fixtures import PlanningModel, scheduled_model, fixture_templates
from app.task_templates import DEFAULT_TEMPLATES_DIR, load_templates

OWNER_CHAT = 111
GOAL = "курс USD/RUB по вторникам"


class _Model:
    def __init__(self, reply: str | None = None, available: bool = True, error: bool = False) -> None:
        self.reply = reply
        self.available = available
        self.error = error

    def model_available(self) -> bool:
        return self.available

    def chat(self, messages):
        if self.error:
            raise RuntimeError("model down")
        return self.reply


def _no_template_model() -> PlanningModel:
    """The model finds no template for the goal: the goal becomes a gap proposal."""

    return PlanningModel({"template": None, "time": None, "weekdays": None, "topic": None, "source": None})


def _unavailable_model() -> _Model:
    return _Model(available=False)


def _registry(*, telegram: bool = True, owner_ids: frozenset[int] = frozenset({OWNER_CHAT})) -> ConnectorRegistry:
    registry = ConnectorRegistry()
    registry.register(cbr_rates_connector(lambda url: b""))
    if telegram:
        registry.register(TelegramOwnerConnector(lambda chat, text: None, owner_ids, lambda: True, self_send_enabled=True))
    return registry


class TemplateLoadTests(unittest.TestCase):
    def test_shipped_template_is_valid(self) -> None:
        templates = load_templates(DEFAULT_TEMPLATES_DIR)
        self.assertNotIn("rate_probe", templates)  # currency is not a shipped template
        self.assertIn("find_prepare_send", templates)
        self.assertEqual(len(templates["find_prepare_send"].steps), 3)

    def _write(self, directory: Path, data: dict) -> None:
        (directory / "t.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def test_unknown_action_is_rejected(self) -> None:
        base = {"id": "bad_template", "title": "Плохой", "keywords": ["x"],
                "steps": [{"title": "Шаг", "action_kind": "shell.exec", "params": {}}]}
        with tempfile.TemporaryDirectory() as tmp:
            self._write(Path(tmp), base)
            with self.assertRaises(ValueError):
                load_templates(Path(tmp))

    def test_bad_id_and_unknown_field_are_rejected(self) -> None:
        good_step = [{"title": "Шаг", "action_kind": "journal.write", "params": None}]
        for data in (
            {"id": "Bad-Id", "title": "T", "keywords": ["x"], "steps": good_step},
            {"id": "good_one", "title": "T", "keywords": ["x"], "steps": good_step, "extra": 1},
        ):
            with self.subTest(data=data), tempfile.TemporaryDirectory() as tmp:
                self._write(Path(tmp), data)
                with self.assertRaises(ValueError):
                    load_templates(Path(tmp))


class PlanningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.templates = fixture_templates()

    def test_model_plan_takes_missing_time_and_weekdays_from_the_text(self) -> None:
        model = PlanningModel({"template": "rate_probe", "time": None, "weekdays": None, "topic": None})
        plan = plan_goal(GOAL, self.templates, model)
        self.assertEqual(plan.template.template_id, "rate_probe")
        self.assertEqual((plan.time, plan.weekdays, plan.source), ("09:00", [2], "model"))

    def test_valid_model_choice_is_used_when_the_goal_states_no_schedule(self) -> None:
        reply = '{"template": "rate_probe", "time": "18:30", "weekdays": [5, 1]}'
        plan = plan_goal("курс доллара", self.templates, _Model(reply))
        self.assertEqual((plan.time, plan.weekdays, plan.source), ("18:30", [1, 5], "model"))

    def test_schedule_written_in_the_goal_beats_the_model(self) -> None:
        # "во вторник в 10:00" is fixed data; a different model answer must not change it.
        reply = '{"template": "rate_probe", "time": "18:30", "weekdays": [5, 1]}'
        plan = plan_goal("курс доллара во вторник в 10:00", self.templates, _Model(reply))
        self.assertEqual((plan.time, plan.weekdays, plan.source), ("10:00", [2], "model"))

    def test_bad_model_answers_give_no_plan(self) -> None:
        # AIC works through the model (owner decision, 28.12.2026): no valid answer, no plan.
        for model in (
            _Model("не JSON"),
            _Model('{"template": "shell_exec", "time": null, "weekdays": null}'),
            _Model(error=True),
            _Model('{"template": "rate_probe"}', available=False),
        ):
            with self.subTest(model=model.reply, available=model.available, error=model.error):
                self.assertIsNone(plan_goal(GOAL, self.templates, model))

    def test_model_with_invalid_time_keeps_text_time(self) -> None:
        reply = '{"template": "rate_probe", "time": "25:99", "weekdays": null}'
        plan = plan_goal("курс USD/RUB в 18:15", self.templates, _Model(reply))
        self.assertEqual((plan.source, plan.time), ("model", "18:15"))

    def test_no_template_gives_none(self) -> None:
        self.assertIsNone(plan_goal("испеки пиццу", self.templates, None))


class GoalServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = SQLiteStore(Path(tmp.name) / "assistant.sqlite3")
        self.store.initialize()
        self.templates = load_templates(DEFAULT_TEMPLATES_DIR)

    def _submit(self, goal: str = GOAL, *, registry=None, gap_limit: int = 5, model=None) -> dict:
        return submit_goal(
            self.store,
            registry or _registry(),
            self.templates,
            goal,
            model=model if model is not None else scheduled_model(),
            gap_limit=gap_limit,
        )

    def test_full_plan_waits_for_owner_approval(self) -> None:
        result = self._submit()
        self.assertEqual(result["status"], "awaiting_approval")
        self.assertEqual(result["requested_level"], 3)
        self.assertEqual(result["schedule_label"], "вт в 09:00")
        self.assertEqual(len(result["steps"]), 3)
        item = self.store.get_work_item(result["work_item_id"])
        self.assertEqual(item["origin"], "aic")
        self.assertEqual(item["status"], "awaiting_approval")
        self.assertEqual(item["approved_level"], 0)
        self.assertEqual(len(item["pending_approvals"]), 1)

    def test_owner_approval_activates_the_task(self) -> None:
        result = self._submit()
        approval = self.store.get_work_item(result["work_item_id"])["pending_approvals"][0]
        self.store.decide_owner_approval(approval["id"], True)
        item = self.store.get_work_item(result["work_item_id"])
        self.assertEqual((item["status"], item["approved_level"]), ("active", 3))

    def test_missing_block_gives_proposal_not_task(self) -> None:
        result = self._submit(registry=_registry(telegram=False))
        self.assertEqual(result["status"], "proposal")
        self.assertTrue(any("telegram-owner" in entry for entry in result["missing"]))
        self.assertEqual(self.store.list_work_items(), [])

    def test_ambiguous_owner_chat_gives_proposal(self) -> None:
        result = self._submit(registry=_registry(owner_ids=frozenset({OWNER_CHAT, 222})))
        self.assertEqual(result["status"], "proposal")
        self.assertEqual(self.store.list_work_items(), [])

    def test_unknown_goal_without_a_working_model_gives_proposal(self) -> None:
        result = self._submit("испеки пиццу", model=_unavailable_model())
        self.assertEqual(result["status"], "proposal")
        self.assertTrue(any("шаблон" in entry for entry in result["missing"]))
        self.assertEqual(self.store.list_work_items(), [])

    def test_unknown_goal_with_a_working_model_waits_for_owner_as_loop_task(self) -> None:
        result = self._submit("испеки пиццу", model=_no_template_model())
        self.assertEqual(result["status"], "awaiting_approval")
        self.assertEqual(self.store.get_work_item(result["work_item_id"])["execution"], "loop")

    def test_gap_proposals_respect_daily_limit(self) -> None:
        first = self._submit("испеки пиццу", gap_limit=1, model=_unavailable_model())
        second = self._submit("налей чай", gap_limit=1, model=_unavailable_model())
        self.assertEqual(first["status"], "proposal")
        self.assertEqual(second["status"], "proposal_limit_reached")

    def test_empty_or_long_goal_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self._submit("   ")
        with self.assertRaises(ValueError):
            self._submit("а" * 401)


if __name__ == "__main__":
    unittest.main()


class DefaultTimeTests(unittest.TestCase):
    def test_weekly_rate_without_a_time_gets_the_template_default(self) -> None:
        # Owner request 2026-12-30: a weekly USD/RUB rate on Tuesdays; the time is not critical.
        templates = load_templates(DEFAULT_TEMPLATES_DIR)
        model = PlanningModel({"template": "find_prepare_send", "time": None, "weekdays": [2], "topic": "курс USD/RUB"})
        plan = plan_goal("курс USD/RUB по вторникам в телеграме", templates, model)
        self.assertEqual(plan.template.template_id, "find_prepare_send")
        self.assertEqual((plan.time, plan.weekdays), ("10:00", [2]))

