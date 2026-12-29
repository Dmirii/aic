"""`/goal` through the shared router (mail channel), wording set, limits and missing-source cases."""

from __future__ import annotations

import tempfile
import unittest

from tests.template_fixtures import course_model, fixture_templates
from tests.test_daily_rates import CBR_XML
from pathlib import Path

from app.commands import build_router
from app.connectors import ConnectorRegistry, cbr_rates_connector
from app.database import SQLiteStore
from app.goal_planner import plan_goal
from app.goal_service import decide_goal_plan, submit_goal
from tests.test_goal_planning import _registry

# Phrasings a person might use for the USD/RUB rate task. The rules path must pick the template.
RATE_PHRASES = [
    "курс USD/RUB",
    "курс доллара каждый день в 10:00",
    "курс доллара по вторникам в 10:00",
    "usd rub в 9:30",
    "доллар к рублю каждый день",
    "пришли курс usd/rub в 10:00 в понедельник",
    "курс доллара по будням в 08:45",
    "usd/rub ежедневно в 18:00",
    "курс доллара по пятницам",
    "каждый день курс USD к RUB в 10:00",
    "курс доллара по субботам в 12:00",
    "сообщи курс доллара в 11:15",
    "usd курс по воскресеньям в 07:30",
    "курс USD/RUB по средам в 10:00",
    "каждое утро курс доллара",
    "курс доллара по четвергам в 16:20",
    "курс usd/rub 1 раз в день в 10:00",
    "курс доллара каждый вторник в 10:10",
    "usd/rub по понедельникам в 9:00",
    "курс доллара сегодня",
]

# Goals that no template covers: they must become a gap proposal, not a task.
NO_TEMPLATE_PHRASES = ["испеки пиццу", "поменяй лампочку в коридоре", "напиши стихотворение о море"]


def _cbr_only() -> ConnectorRegistry:
    registry = ConnectorRegistry()
    registry.register(cbr_rates_connector(lambda url: CBR_XML))
    return registry


class WordingSetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.templates = fixture_templates()

    @unittest.skip("Формулировки проверяет реальная модель на машине владельца (docs/goal-phrasings.md); тестовая заглушка их не различает.")
    def test_rate_phrasings_pick_the_rate_template(self) -> None:
        for phrase in RATE_PHRASES:
            with self.subTest(phrase=phrase):
                plan = plan_goal(phrase, self.templates, course_model(), registry=_cbr_only())
                self.assertIsNotNone(plan)
                self.assertEqual(plan.template.template_id, "read_prepare_send")
                self.assertEqual(plan.source_choice["connector_id"], "cbr-rates")

    def test_time_and_weekdays_are_read_from_the_text(self) -> None:
        # The text wins over the model's time (the model's answer is 09:00 in course_model).
        plan = plan_goal("курс USD/RUB по вторникам в 10:00", self.templates, course_model(), registry=_cbr_only())
        self.assertEqual((plan.time, plan.weekdays), ("10:00", [2]))
        plan = plan_goal("курс доллара по будням в 08:45", self.templates, course_model(), registry=_cbr_only())
        self.assertEqual(plan.time, "08:45")

    def test_unrelated_goals_have_no_template(self) -> None:
        for phrase in NO_TEMPLATE_PHRASES:
            with self.subTest(phrase=phrase):
                self.assertIsNone(plan_goal(phrase, self.templates, None))


class ChannelAndLimitTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = SQLiteStore(Path(tmp.name) / "assistant.sqlite3")
        self.store.initialize()
        self.templates = fixture_templates()

    def _router(self, registry=None):
        registry = registry or _registry()
        return build_router(
            lambda goal: submit_goal(self.store, registry, self.templates, goal, model=course_model(), gap_limit=5),
            lambda prefix, approve: decide_goal_plan(self.store, prefix, approve),
        )

    def test_mail_goal_runs_the_same_router_and_approval(self) -> None:
        router = self._router()
        reply = router.execute("/goal курс USD/RUB по вторникам в 10:00", "mail")
        self.assertIn("ждёт вашего решения", reply)
        short = reply.split("/approve ", 1)[1].split()[0]
        # Owner decision 2026-12-26: approval is owner-only; mail can never approve, so the plan waits.
        self.assertIn("только владельцу", router.execute(f"/approve {short}", "mail"))
        self.assertIn("одобрена", router.execute(f"/approve {short}", "chat", is_owner=True))
        items = self.store.list_work_items(status="active", limit=10)
        self.assertEqual(len(items), 1)

    def test_missing_cbr_source_becomes_a_proposal_not_a_task(self) -> None:
        inner = _registry()

        class _NoCbr:
            def is_available(self, connector_id):
                return False if connector_id == "cbr-rates" else inner.is_available(connector_id)

            def __getattr__(self, name):
                return getattr(inner, name)

        result = submit_goal(self.store, _NoCbr(), self.templates, "курс USD/RUB", model=course_model(), gap_limit=5)
        self.assertEqual(result["status"], "proposal")
        self.assertEqual(self.store.list_work_items(status="awaiting_approval", limit=10), [])

    def test_daily_gap_limit_stops_proposals_and_resets_next_day(self) -> None:
        results = [
            self.store.create_gap_proposal("цель", None, ["блок"], limit=2, local_date="2026-12-26")
            for _ in range(3)
        ]
        self.assertIsNotNone(results[0])
        self.assertIsNotNone(results[1])
        self.assertIsNone(results[2])
        # The next local day starts again (the date comes from the caller's local clock).
        self.assertIsNotNone(
            self.store.create_gap_proposal("цель", None, ["блок"], limit=2, local_date="2026-12-27")
        )


if __name__ == "__main__":
    unittest.main()
