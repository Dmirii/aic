"""R1 reliability checks: proposal limit under concurrency, local day boundary, midnight and time zone.

No timeout tests: the owner decided on 2026-12-26 that background steps have no timeout,
only duration logging (`work_step_done`, ms).
"""

from __future__ import annotations

import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.database import SQLiteStore
from app.work_cycle import WorkCycle
from tests.test_work_cycle import FakeModel

STOCKHOLM = timezone(timedelta(hours=1))


class _StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = SQLiteStore(Path(self._tmp.name) / "assistant.sqlite3")
        self.store.initialize()

    def tearDown(self) -> None:
        self._tmp.cleanup()


class GapProposalLimitTests(_StoreCase):
    def test_concurrent_proposals_never_exceed_daily_limit(self) -> None:
        limit = 5
        threads_count = 20
        barrier = threading.Barrier(threads_count)
        results: list[object] = []
        lock = threading.Lock()

        def worker(index: int) -> None:
            barrier.wait()
            outcome = self.store.create_gap_proposal(
                f"Цель {index}", None, ["Блок"], limit=limit, local_date="2026-12-28"
            )
            with lock:
                results.append(outcome)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(threads_count)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        accepted = [item for item in results if item is not None]
        self.assertEqual(len(accepted), limit)
        self.assertEqual(len(results) - len(accepted), threads_count - limit)

    def test_limit_resets_on_the_next_local_day(self) -> None:
        first = self.store.create_gap_proposal("Цель", None, ["Блок"], limit=1, local_date="2026-12-28")
        second_same_day = self.store.create_gap_proposal("Цель", None, ["Блок"], limit=1, local_date="2026-12-28")
        next_day = self.store.create_gap_proposal("Цель", None, ["Блок"], limit=1, local_date="2026-12-29")
        self.assertIsNotNone(first)
        self.assertIsNone(second_same_day)
        self.assertIsNotNone(next_day)
        self.assertEqual(next_day["day"], "2026-12-29")


class DailyRunBoundaryTests(_StoreCase):
    def _scheduled_item(self, schedule_time: str) -> str:
        item = self.store.create_work_item(
            "Ежедневная проверка", "Черновик", origin="aic", requested_level=1, step_budget=10
        )
        self.store.add_work_step(item["id"], "Черновик на день", "draft.write_internal")
        with self.store._connection() as connection:
            with connection:
                connection.execute(
                    "UPDATE work_items SET schedule_time = ?, status = 'active' WHERE id = ?",
                    (schedule_time, item["id"]),
                )
        return item["id"]

    def test_due_items_respect_the_local_date_and_time(self) -> None:
        item_id = self._scheduled_item("23:59")
        self.assertEqual([row["id"] for row in self.store.due_daily_items("23:59", "2026-12-28")], [item_id])
        self.assertEqual(self.store.due_daily_items("00:01", "2026-12-29"), [])

        self.store.start_daily_run(item_id, "2026-12-28")
        # Same day, later check: no second run.
        self.assertEqual(self.store.due_daily_items("23:59", "2026-12-28"), [])
        # Next day, time not yet reached: nothing. At the scheduled time: runs again.
        self.assertEqual(self.store.due_daily_items("00:01", "2026-12-29"), [])
        self.assertEqual([row["id"] for row in self.store.due_daily_items("23:59", "2026-12-29")], [item_id])

    def test_cycle_uses_the_owner_local_clock_across_midnight(self) -> None:
        item_id = self._scheduled_item("23:59")
        model = FakeModel()
        clock_value = [datetime(2026, 12, 28, 23, 59, tzinfo=STOCKHOLM)]
        self.store.set_work_cycle_enabled(True)
        cycle = WorkCycle(self.store, model, clock=lambda: clock_value[0])

        first = cycle.tick(5)
        self.assertEqual(first["executed"], 1)
        item = self.store.get_work_item(item_id)
        self.assertEqual(item["last_run_date"], "2026-12-28")

        # 00:01 on the next local day: the 23:59 schedule is not due yet.
        clock_value[0] = datetime(2026, 12, 29, 0, 1, tzinfo=STOCKHOLM)
        self.assertEqual(cycle.tick(5)["executed"], 0)

        # 23:59 on the next local day: the run starts again on its own date.
        clock_value[0] = datetime(2026, 12, 29, 23, 59, tzinfo=STOCKHOLM)
        self.assertEqual(cycle.tick(5)["executed"], 1)
        self.assertEqual(self.store.get_work_item(item_id)["last_run_date"], "2026-12-29")


if __name__ == "__main__":
    unittest.main()
