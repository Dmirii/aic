"""Global task "currency alert": daily USD/RUB from the central bank, saved and sent to the owner.

  D1 a daily schedule needs level-3 approval; clearing it needs no approval
  D2 the full daily chain runs at the scheduled time, not before it
  D3 the next day restarts the chain; a second tick the same day does nothing
  D4 a paused item never restarts on schedule
  D5 Telegram recipients must be on the owner's allowlist; templates are restricted
  D6 a missing memory fact stops the send step with a code, never a partial message
"""

from datetime import datetime
import asyncio
import json
import sqlite3
import tempfile
from contextlib import closing
import unittest
from dataclasses import replace
from pathlib import Path

import httpx

from app.api import create_app
from app.artifacts import ArtifactStore
from app.connectors import ConnectorRegistry, TelegramOwnerConnector, cbr_rates_connector
from app.database import SQLiteStore
from app.settings import Settings
from app.work_cycle import WorkCycle

OWNER_CHAT = 111
CBR_XML = (
    '<?xml version="1.0" encoding="windows-1251"?>'
    '<ValCurs Date="21.12.2026" name="Foreign Currency Market">'
    '<Valute ID="R01235"><NumCode>840</NumCode><CharCode>USD</CharCode><Nominal>1</Nominal>'
    "<Name>Доллар США</Name><Value>82,7624</Value></Valute>"
    '<Valute ID="R01239"><NumCode>978</NumCode><CharCode>EUR</CharCode><Nominal>1</Nominal>'
    "<Name>Евро</Name><Value>88,6137</Value></Valute>"
    "</ValCurs>"
).encode("cp1251")


class FakeModel:
    def chat(self, messages):
        return "черновик"

    def model_available(self) -> bool:
        return True

    def close(self) -> None:
        pass


class DailyRateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.store = SQLiteStore(root / "assistant.sqlite3")
        self.store.initialize()
        self.sent: list[tuple[int, str]] = []
        self.fetches = 0
        self.now = datetime(2026, 12, 21, 8, 59).astimezone()

        def fetch(url: str) -> bytes:
            self.fetches += 1
            return CBR_XML

        self.registry = ConnectorRegistry()
        self.registry.register(cbr_rates_connector(fetch))
        self.registry.register(
            TelegramOwnerConnector(lambda chat, text: self.sent.append((chat, text)), frozenset({OWNER_CHAT}), lambda: True)
        )
        self.cycle = WorkCycle(
            self.store,
            FakeModel(),
            connectors=self.registry,
            artifacts=ArtifactStore(self.store, root=root / "connector-artifacts"),
            clock=lambda: self.now,
        )
        self.store.set_work_cycle_enabled(True)

        item = self.store.create_work_item(
            "Оповещение о курсе валют", "Каждый день присылать курс USD/RUB", origin="global",
            requested_level=3, step_budget=10,
        )
        self.item_id = item["id"]
        self._add_steps()
        self.store.request_work_item_scope(self.item_id)
        approval = self.store.get_work_item(self.item_id)["pending_approvals"][0]
        self.store.decide_owner_approval(approval["id"], True)
        self.assertEqual(self.store.get_work_item(self.item_id)["approved_level"], 3)

    def _add_steps(self) -> None:
        steps = [
            ("1.2 Найти курс USD/RUB (ЦБ РФ)", "source.read_connector",
             {"connector_id": "cbr-rates", "action": "rate", "currency": "USD"}),
            ("1.3 Сохранить курс в память задачи", "memory.task_write",
             {"key": "usd_rub", "connector_id": "cbr-rates", "action": "rate"}),
            ("1.4 Отправить в Telegram", "external.send_message",
             {"connector_id": "telegram-owner", "action": "send", "chat_id": OWNER_CHAT,
              "template": "Курс USD/RUB: {usd_rub[rate_rub]} ₽ на {usd_rub[date]}"}),
        ]
        for title, kind, params in steps:
            canonical = self.registry.check_step(kind, params)
            self.store.add_work_step(self.item_id, title, kind, json.dumps(canonical, ensure_ascii=False))

    def _at(self, day: int, hour: int, minute: int = 0) -> None:
        self.now = datetime(2026, 12, day, hour, minute).astimezone()

    def _status(self):
        return self.store.get_work_item(self.item_id)

    def _approve_pending_sends(self) -> int:
        """The send waits after external text (owner decision 2026-12-31): the owner approves it once."""
        approvals = [a for a in self._status()["pending_approvals"] if a["kind"] == "action"]
        for approval in approvals:
            self.store.decide_owner_approval(approval["id"], True)
        return len(approvals)

    def test_d2_chain_runs_at_schedule_time_not_before(self) -> None:
        self.store.set_work_schedule(self.item_id, "09:00")
        self.cycle.tick(3)  # 08:59: not due
        self.assertEqual(self.fetches, 0)
        self.assertEqual(self.sent, [])

        self._at(21, 9, 0)
        for _ in range(3):
            self.cycle.tick(1)
        self.assertEqual(self.fetches, 1)
        # After external text the send waits for the owner: nothing is sent yet.
        self.assertEqual(self.sent, [])
        self.assertEqual(self._status()["steps"][2]["status"], "awaiting_approval")
        self.assertEqual(self._approve_pending_sends(), 1)
        self.cycle.tick(3)
        self.assertEqual(self.sent, [(OWNER_CHAT, f"Задача ({self.item_id[:8]}): Курс USD/RUB: 82.7624 ₽ на 21.12.2026")])
        memory = self.store.get_task_memory(self.item_id)
        self.assertEqual(memory["usd_rub"]["value"]["rate_rub"], 82.7624)
        self.assertEqual([step["status"] for step in self._status()["steps"]], ["done"] * 3)

    def test_d3_next_day_restarts_and_same_day_does_not_repeat(self) -> None:
        self.store.set_work_schedule(self.item_id, "09:00")
        self._at(21, 9, 0)
        for _ in range(3):
            self.cycle.tick(1)
        self.assertEqual(self._approve_pending_sends(), 1)
        self.cycle.tick(3)
        self.cycle.tick(3)  # same day: nothing more
        self.assertEqual(len(self.sent), 1)

        self._at(22, 9, 0)
        for _ in range(3):
            self.cycle.tick(1)
        self.assertEqual(self._approve_pending_sends(), 1)
        self.cycle.tick(3)
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self._status()["last_run_date"], "2026-12-22")
        self.assertEqual(self._status()["steps_used"], 3)

    def test_d4_paused_item_never_restarts_on_schedule(self) -> None:
        self.store.set_work_schedule(self.item_id, "09:00")
        self.store.set_work_item_status(self.item_id, "pause")
        self._at(21, 9, 30)
        self.cycle.tick(3)
        self.assertEqual(self.sent, [])
        self.assertEqual(self._status()["last_run_date"], None)

    def test_d5_recipient_and_template_rules(self) -> None:
        with self.assertRaises(ValueError):
            self.registry.check_step("external.send_message",
                                     {"connector_id": "telegram-owner", "action": "send", "chat_id": 999,
                                      "template": "x"})
        with self.assertRaises(ValueError):
            self.registry.check_step("external.send_message",
                                     {"connector_id": "telegram-owner", "action": "send", "chat_id": OWNER_CHAT,
                                      "template": "{usd_rub.rate_rub}"})
        with self.assertRaises(ValueError):
            self.registry.check_step("source.read_connector",
                                     {"connector_id": "cbr-rates", "action": "rate", "currency": "usd1"})
        with self.assertRaises(ValueError):
            self.registry.check_step("memory.task_write", {"key": "../x", "connector_id": "cbr-rates", "action": "rate"})

    def test_d6_missing_fact_stops_send_with_code(self) -> None:
        self.store.set_work_item_status(self.item_id, "cancel")  # isolate this check from the global task
        item = self.store.create_work_item("Без памяти", "Цель", origin="aic", requested_level=2, step_budget=5)
        canonical = self.registry.check_step(
            "external.send_message",
            {"connector_id": "telegram-owner", "action": "send", "chat_id": OWNER_CHAT, "template": "{usd_rub[rate_rub]}"},
        )
        self.store.add_work_step(item["id"], "Отправить", "external.send_message", json.dumps(canonical))
        self.cycle.tick(1)
        # No value is sent. The owner hears about the failed step, with the ways to decide (2026-12-29).
        self.assertEqual(len(self.sent), 1)
        self.assertIn("не выполнен", self.sent[0][1])
        self.assertIn("/retry", self.sent[0][1])
        steps = self.store.get_work_item(item["id"])["steps"]
        self.assertEqual(steps[0]["status"], "failed")
        with closing(sqlite3.connect(self.store.path)) as connection:
            outcome = connection.execute("SELECT status, summary FROM step_results").fetchone()
        self.assertEqual(outcome, ("failed", "memory_missing"))


class DailyScheduleApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.settings = replace(
            Settings.from_env(),
            database_path=root / "assistant.sqlite3",
            local_files_root=root / "data" / "aic-files",
        )
        self.store = SQLiteStore(self.settings.database_path)
        self.store.initialize()
        self.app = create_app(self.settings, self.store, FakeModel())

    def _run(self, scenario) -> None:
        async def runner() -> None:
            async with self.app.router.lifespan_context(self.app):
                transport = httpx.ASGITransport(app=self.app)
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
                    await scenario(client)

        asyncio.run(runner())

    def test_d1_schedule_needs_level_three_approval(self) -> None:
        async def scenario(client) -> None:
            item = (await client.post(
                "/v1/work-items",
                json={"origin": "global", "title": "Курс", "goal": "Цель", "requested_level": 3, "step_budget": 10},
            )).json()
            # Draft (not approved): the schedule is refused.
            refused = await client.put(f"/v1/work-items/{item['id']}/schedule", json={"time": "09:00"})
            self.assertEqual(refused.status_code, 409)
            # Clearing a schedule never needs approval.
            cleared = await client.put(f"/v1/work-items/{item['id']}/schedule", json={"time": None})
            self.assertEqual(cleared.status_code, 200)
            bad = await client.put(f"/v1/work-items/{item['id']}/schedule", json={"time": "9am"})
            self.assertEqual(bad.status_code, 422)

        self._run(scenario)


if __name__ == "__main__":
    unittest.main()
