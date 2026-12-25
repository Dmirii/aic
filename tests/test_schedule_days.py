"""Schedule day rules (phase 3): weekdays and calendar dates on top of the start time."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path

from app.database import SQLiteStore, normalize_schedule_days, schedule_label, schedule_matches

MONDAY = "2026-12-21"
TUESDAY = "2026-12-22"
FRIDAY = "2026-12-25"


class DayRuleTests(unittest.TestCase):
    def test_reference_dates_are_the_expected_weekdays(self) -> None:
        self.assertEqual(date.fromisoformat(MONDAY).isoweekday(), 1)
        self.assertEqual(date.fromisoformat(TUESDAY).isoweekday(), 2)
        self.assertEqual(date.fromisoformat(FRIDAY).isoweekday(), 5)

    def test_normalize_sorts_and_dedupes(self) -> None:
        self.assertEqual(normalize_schedule_days([5, 1, 1], None), ("1,5", None))
        self.assertEqual(
            normalize_schedule_days(None, [FRIDAY, FRIDAY, "2026-12-24"]),
            (None, "2026-12-24,2026-12-25"),
        )
        self.assertEqual(normalize_schedule_days(None, None), (None, None))

    def test_normalize_rejects_bad_input(self) -> None:
        bad = [
            ([], None),
            ([0], None),
            ([8], None),
            ([True], None),
            (None, []),
            (None, ["2026-02-30"]),
            (None, ["25.12.2026"]),
            (None, [FRIDAY] * 1 + ["2027-01-%02d" % n for n in range(1, 61)]),
        ]
        for weekdays, dates in bad:
            with self.subTest(weekdays=weekdays, dates=dates):
                with self.assertRaises(ValueError):
                    normalize_schedule_days(weekdays, dates)

    def test_matching_rules(self) -> None:
        # No day rule: every day.
        self.assertTrue(schedule_matches(None, None, TUESDAY))
        # Weekdays: Monday, Wednesday, Friday only.
        self.assertTrue(schedule_matches("1,3,5", None, MONDAY))
        self.assertFalse(schedule_matches("1,3,5", None, TUESDAY))
        # Dates: only the listed day.
        self.assertTrue(schedule_matches(None, FRIDAY, FRIDAY))
        self.assertFalse(schedule_matches(None, FRIDAY, MONDAY))
        # Both: both must match.
        self.assertTrue(schedule_matches("5", FRIDAY, FRIDAY))
        self.assertFalse(schedule_matches("1", FRIDAY, FRIDAY))

    def test_labels(self) -> None:
        self.assertIsNone(schedule_label({"schedule_time": None}))
        self.assertEqual(
            schedule_label({"schedule_time": "09:00", "schedule_weekdays": None, "schedule_dates": None}),
            "ежедневно в 09:00",
        )
        self.assertEqual(
            schedule_label({"schedule_time": "09:00", "schedule_weekdays": "1,3,5", "schedule_dates": None}),
            "пн, ср, пт в 09:00",
        )
        self.assertEqual(
            schedule_label({"schedule_time": "18:30", "schedule_weekdays": None, "schedule_dates": "2026-12-25,2027-01-01"}),
            "даты 25.12.2026, 01.01.2027 в 18:30",
        )


class ScheduleStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = SQLiteStore(Path(tmp.name) / "assistant.sqlite3")
        self.store.initialize()
        item = self.store.create_work_item("Расписание", "Проверка дней", origin="global", requested_level=1, step_budget=5)
        self.item_id = item["id"]
        self.store.add_work_step(self.item_id, "Запись", "journal.write", None)
        self.store.request_work_item_scope(self.item_id)
        approval = self.store.get_work_item(self.item_id)["pending_approvals"][0]
        self.store.decide_owner_approval(approval["id"], True)
        self.assertEqual(self.store.get_work_item(self.item_id)["status"], "active")

    def _due_ids(self, local_date: str) -> list[str]:
        return [row["id"] for row in self.store.due_daily_items("23:59", local_date)]

    def test_schema_has_day_columns(self) -> None:
        self.assertEqual(self.store.status_summary()["schema_version"], 12)

    def test_weekday_rule_is_enforced(self) -> None:
        self.store.set_work_schedule(self.item_id, "09:00", weekdays=[1, 3, 5])
        self.assertEqual(self._due_ids(MONDAY), [self.item_id])
        self.assertEqual(self._due_ids(TUESDAY), [])

    def test_date_rule_is_enforced(self) -> None:
        self.store.set_work_schedule(self.item_id, "09:00", dates=[FRIDAY])
        self.assertEqual(self._due_ids(FRIDAY), [self.item_id])
        self.assertEqual(self._due_ids(MONDAY), [])

    def test_clearing_schedule_clears_day_rule(self) -> None:
        self.store.set_work_schedule(self.item_id, "09:00", weekdays=[1])
        item = self.store.set_work_schedule(self.item_id, None)
        self.assertIsNone(item["schedule_weekdays"])
        self.assertIsNone(item["schedule_dates"])
        self.assertIsNone(item["schedule_label"])

    def test_day_rule_needs_a_time(self) -> None:
        with self.assertRaises(ValueError):
            self.store.set_work_schedule(self.item_id, None, weekdays=[1])

    def test_item_view_has_readable_label(self) -> None:
        item = self.store.set_work_schedule(self.item_id, "09:00", weekdays=[1, 3, 5])
        self.assertEqual(item["schedule_label"], "пн, ср, пт в 09:00")


if __name__ == "__main__":
    unittest.main()
