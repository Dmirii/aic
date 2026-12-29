"""Source-read retries (owner decision 28.12.2026, third review).

A failed source read is retried after 20 min, 40 min and 1 h. When all three
retries fail, the step is held, the task is paused with `source_unavailable`,
and the owner is told. Resuming the task gives the step a fresh series.
"""

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.artifacts import ArtifactStore
from app.connectors import CallableConnector, ConnectorRegistry
from app.database import SQLiteStore
from app.work_cycle import SOURCE_RETRY_DELAYS_SECONDS, WorkCycle

PAST = "2000-01-01T00:00:00+00:00"


class SourceRetryTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = SQLiteStore(self.root / "assistant.sqlite3")
        self.store.initialize()
        self.store.set_work_cycle_enabled(True)
        self.now = datetime(2026, 12, 22, 9, 0).astimezone()
        self.calls = 0
        self.fail = True
        self.owner_messages: list[tuple[int, str]] = []

    def _read_handler(self, params):
        self.calls += 1
        if self.fail:
            raise RuntimeError("provider down")
        return {"items": [1]}

    def _cycle(self) -> WorkCycle:
        registry = ConnectorRegistry()
        registry.register(CallableConnector("slow", "Источник", "source", {"read": self._read_handler}, lambda: True))
        owner = CallableConnector(
            "telegram-owner", "Telegram", "channel", {"send": self._send}, lambda: True
        )
        owner.allowed_chat_ids = frozenset({111})
        registry.register(owner)
        return WorkCycle(
            self.store,
            None,
            connectors=registry,
            artifacts=ArtifactStore(self.store, root=self.root / "artifacts"),
            clock=lambda: self.now,
            step_timeout_seconds=5,
        )

    def _send(self, params):
        self.owner_messages.append((params["chat_id"], params["text"]))
        return {"ok": True}

    def _item_with_read_step(self) -> str:
        item = self.store.create_work_item("Курс", "проверка", origin="global", requested_level=2, step_budget=9)
        self.store.add_work_step(
            item["id"], "Прочитать курс", "connector.call",
            json.dumps({"connector_id": "slow", "action": "read", "role": "read"}),
        )
        self.store.request_work_item_scope(item["id"])
        approval = self.store.get_work_item(item["id"])["pending_approvals"][0]
        self.store.decide_owner_approval(approval["id"], True)
        return item["id"]

    def _step(self, item_id: str) -> dict:
        return self.store.get_work_item(item_id)["steps"][0]

    def _make_due(self, step_id: str) -> None:
        with self.store._connection() as connection:
            with connection:
                connection.execute("UPDATE work_steps SET retry_after = ? WHERE id = ?", (PAST, step_id))

    def test_delays_are_20_40_and_60_minutes(self) -> None:
        self.assertEqual(SOURCE_RETRY_DELAYS_SECONDS, (20 * 60, 40 * 60, 60 * 60))

    def test_first_failure_schedules_retry_in_20_minutes_and_waits(self) -> None:
        item_id = self._item_with_read_step()
        self._cycle().tick(1)
        step = self._step(item_id)
        self.assertEqual(step["status"], "authorized")
        self.assertEqual(self.store.get_work_item(item_id)["status"], "active")
        retry_at = datetime.fromisoformat(self._row(step["id"])["retry_after"])
        delta = retry_at - datetime.now(timezone.utc)
        self.assertTrue(timedelta(minutes=19) < delta <= timedelta(minutes=20), delta)
        # Not due yet: the next tick does not call the source again.
        calls_before = self.calls
        self._cycle().tick(1)
        self.assertEqual(self.calls, calls_before)

    def test_retry_that_succeeds_completes_the_step(self) -> None:
        item_id = self._item_with_read_step()
        self._cycle().tick(1)
        self.fail = False
        self._make_due(self._step(item_id)["id"])
        self._cycle().tick(1)
        self.assertEqual(self._step(item_id)["status"], "done")
        self.assertEqual(self.store.get_work_item(item_id)["status"], "completed")

    def test_three_failed_retries_pause_the_task_and_notify_owner(self) -> None:
        item_id = self._item_with_read_step()
        for _ in range(4):  # first attempt + three retries
            self._cycle().tick(1)
            self._make_due(self._step(item_id)["id"])
        item = self.store.get_work_item(item_id)
        self.assertEqual(item["status"], "paused")
        self.assertEqual(item["error_code"], "source_unavailable")
        self.assertEqual(self._step(item_id)["status"], "authorized")  # held, not failed
        self.assertEqual(self.calls, 4)
        self.assertEqual(len(self.owner_messages), 1)
        chat_id, text = self.owner_messages[0]
        self.assertEqual(chat_id, 111)
        self.assertTrue(text.startswith(f"Задача ({item_id[:8]}): "), text)
        self.assertNotIn("provider down", text)  # provider text stays out of the owner message
        events = [e["event_type"] for e in self.store.list_journal(limit=50)]
        self.assertIn("work_step_retry", events)
        self.assertIn("work_item_paused", events)

    def test_paused_task_does_not_run_until_owner_resumes(self) -> None:
        item_id = self._item_with_read_step()
        for _ in range(4):
            self._cycle().tick(1)
            self._make_due(self._step(item_id)["id"])
        calls = self.calls
        self._cycle().tick(1)
        self.assertEqual(self.calls, calls)

    def test_owner_resume_gives_a_fresh_series_of_retries(self) -> None:
        item_id = self._item_with_read_step()
        for _ in range(4):
            self._cycle().tick(1)
            self._make_due(self._step(item_id)["id"])
        self.store.set_work_item_status(item_id, "resume")
        self.assertEqual(self.store.get_work_item(item_id)["status"], "active")
        self.assertEqual(self._row(self._step(item_id)["id"])["attempts"], 0)
        self.fail = False
        self._cycle().tick(1)
        self.assertEqual(self._step(item_id)["status"], "done")

    def test_missing_owner_chat_still_pauses_the_task(self) -> None:
        item_id = self._item_with_read_step()
        cycle = self._cycle()
        cycle.connectors._connectors.pop("telegram-owner")  # no owner channel configured
        for _ in range(4):
            cycle.tick(1)
            self._make_due(self._step(item_id)["id"])
        self.assertEqual(self.store.get_work_item(item_id)["status"], "paused")
        self.assertEqual(self.owner_messages, [])

    def test_schema_version_is_13_and_steps_have_retry_columns(self) -> None:
        self.assertEqual(self.store.status_summary()["schema_version"], 13)
        with self.store._connection() as connection:
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(work_steps)").fetchall()}
        self.assertTrue({"attempts", "retry_after"} <= columns)

    def _row(self, step_id: str) -> dict:
        with self.store._connection() as connection:
            return dict(connection.execute("SELECT * FROM work_steps WHERE id = ?", (step_id,)).fetchone())


if __name__ == "__main__":
    unittest.main()
