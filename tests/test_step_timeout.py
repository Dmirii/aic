"""Step time limit (owner decision 28.12.2026, value to be corrected later).

A step that runs past the limit fails with `step_timeout`; its late result is not recorded.
"""

import json
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

from app.artifacts import ArtifactStore
from app.connectors import CallableConnector, ConnectorRegistry
from app.database import SQLiteStore
from app.work_cycle import STEP_TIMEOUT_SECONDS, WorkCycle


class StepTimeoutTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = SQLiteStore(self.root / "assistant.sqlite3")
        self.store.initialize()
        self.store.set_work_cycle_enabled(True)
        self.now = datetime(2026, 12, 22, 9, 0).astimezone()

    def _cycle(self, handler, timeout: float) -> WorkCycle:
        registry = ConnectorRegistry()
        registry.register(CallableConnector("slow", "Медленный источник", "source", {"read": handler}, lambda: True))
        return WorkCycle(
            self.store,
            None,
            connectors=registry,
            artifacts=ArtifactStore(self.store, root=self.root / "artifacts"),
            clock=lambda: self.now,
            step_timeout_seconds=timeout,
        )

    def _item_with_read_step(self) -> str:
        item = self.store.create_work_item("Проверка лимита", "проверка", origin="global", requested_level=2, step_budget=5)
        self.store.add_work_step(item["id"], "Прочитать", "connector.call", json.dumps({"connector_id": "slow", "action": "read", "role": "read"}))
        self.store.request_work_item_scope(item["id"])
        approval = self.store.get_work_item(item["id"])["pending_approvals"][0]
        self.store.decide_owner_approval(approval["id"], True)
        return item["id"]

    def test_default_limit_is_300_seconds(self) -> None:
        self.assertEqual(STEP_TIMEOUT_SECONDS, 300.0)

    def test_slow_step_fails_with_timeout_and_late_result_is_dropped(self) -> None:
        def slow(params):
            time.sleep(0.6)
            return {"items": [1]}

        item_id = self._item_with_read_step()
        cycle = self._cycle(slow, timeout=0.1)
        cycle.tick(1)
        step = self.store.get_work_item(item_id)["steps"][0]
        self.assertEqual(step["status"], "failed")
        failed = [e for e in self.store.list_journal(limit=20) if e["event_type"] == "work_step_failed"]
        self.assertTrue(any("step_timeout" in e["summary"] for e in failed), failed)
        time.sleep(0.8)  # the late result arrives after the limit; it must not complete the step
        self.assertEqual(self.store.get_work_item(item_id)["steps"][0]["status"], "failed")

    def test_fast_step_is_not_affected(self) -> None:
        item_id = self._item_with_read_step()
        cycle = self._cycle(lambda params: {"items": [1, 2]}, timeout=5)
        cycle.tick(1)
        self.assertEqual(self.store.get_work_item(item_id)["steps"][0]["status"], "done")


if __name__ == "__main__":
    unittest.main()
