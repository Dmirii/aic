"""Stage 2 tool `reminder.create`: a one-off task that sends the text back to the request's channel once."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from app.artifacts import ArtifactStore
from app.connectors import ConnectorRegistry
from app.database import SQLiteStore
from app.reminders import ReminderError, check_reminder, create_reminder
from app.work_cycle import WorkCycle

NOW = datetime(2027, 1, 10, 9, 0).astimezone()


class ReminderCheckTests(unittest.TestCase):
    def test_reminder_parameters_are_checked_in_code(self) -> None:
        good = {"text": "  позвонить ", "at": "2027-01-11 10:30"}
        self.assertEqual(check_reminder(good, now=NOW), {"text": "позвонить", "at": "2027-01-11 10:30"})
        bad = [
            {"text": "x", "at": "2027-01-09 10:00"},  # in the past
            {"text": "x", "at": "завтра в 10"},  # not the format
            {"text": "x", "at": "2028-06-01 10:00"},  # too far
            {"text": "", "at": "2027-01-11 10:30"},  # no text
            {"text": "x", "at": "2027-01-11 10:30", "channel": "mail"},  # unknown field
        ]
        for params in bad:
            with self.subTest(params=params):
                with self.assertRaises(ValueError):
                    check_reminder(params, now=NOW)


class ReminderRunTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = SQLiteStore(Path(tmp.name) / "assistant.sqlite3")
        self.store.initialize()
        self.store.set_work_cycle_enabled(True)
        self.connectors = ConnectorRegistry()
        self.root = Path(tmp.name)
        self.origin = self.store.create_work_item(
            "просьба", "просьба", origin="user", requested_level=2, step_budget=5,
            reply_channel="chat", reply_session="s1",
        )

    def _cycle(self, model=None, clock=None) -> WorkCycle:
        return WorkCycle(self.store, model, connectors=self.connectors,
                         artifacts=ArtifactStore(self.store, root=self.root / "artifacts"), clock=clock)

    def test_reminder_is_sent_to_the_request_channel_once(self) -> None:
        origin = self.store.get_work_item(self.origin["id"])
        reminder = create_reminder(self.store, {"text": "проверить курс", "at": "2027-01-10 10:00"}, origin)
        self.assertEqual(self.store.get_work_item(reminder["id"])["reply_channel"], "chat")
        clock = lambda: datetime(2027, 1, 10, 10, 0).astimezone()  # noqa: E731
        sent: list[tuple[str, str]] = []
        with mock.patch.object(WorkCycle, "deliver_to_reply_channel",
                               side_effect=lambda item, text: sent.append((item["reply_session"], text)) or "ok"):
            self._cycle(clock=clock).tick(max_steps=3)
            self._cycle(clock=clock).tick(max_steps=3)  # a second tick the same day must not send again
        self.assertEqual(sent, [("s1", "Напоминание: проверить курс")])
        self.assertEqual(self.store.get_work_item(reminder["id"])["status"], "completed")

    def test_reminder_without_channel_or_past_time_is_refused(self) -> None:
        no_channel = self.store.create_work_item("x", "x", origin="user", requested_level=2, step_budget=5)
        with self.assertRaises(ReminderError) as caught:
            create_reminder(self.store, {"text": "x", "at": "2027-01-11 10:00"}, self.store.get_work_item(no_channel["id"]))
        self.assertEqual(caught.exception.code, "reminder_no_channel")
        with self.assertRaises(ReminderError) as caught:
            create_reminder(self.store, {"text": "x", "at": "2020-01-01 10:00"}, self.store.get_work_item(self.origin["id"]))
        self.assertEqual(caught.exception.code, "reminder_refused")
        self.assertEqual(len(self.store.list_work_items()), 2, "refused reminders leave no task behind")

    def test_reminder_is_a_proposable_tool_and_checked_before_planning(self) -> None:
        from app.tool_registry import PROPOSABLE_TOOLS
        self.assertEqual(dict(PROPOSABLE_TOOLS["reminder.create"].arguments), {"text": "str", "at": "str"})
        with self.assertRaises(ValueError):
            self.connectors.check_step("reminder.create", {"text": "x", "at": "не дата"})


if __name__ == "__main__":
    unittest.main()


class ReminderLoopTests(unittest.TestCase):
    def test_model_proposal_in_chat_creates_the_reminder_task(self) -> None:
        from app.task_agent import run_chat_turn
        from tests.test_chat_task_loop import SequenceModel

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = SQLiteStore(Path(tmp.name) / "assistant.sqlite3")
        store.initialize()
        store.set_work_cycle_enabled(True)
        connectors = ConnectorRegistry()
        call = json.dumps({"tool": "reminder.create", "arguments": {"text": "оплатить счёт", "at": "2027-01-15 18:00"}},
                          ensure_ascii=False)
        model = SequenceModel(call, '{"done": true, "answer": "Напомню 15 января в 18:00.", "goal_met": true, "missing": ""}')
        cycle = WorkCycle(store, model, connectors=connectors,
                          artifacts=ArtifactStore(store, root=Path(tmp.name) / "artifacts"))
        from app.task_agent import CHAT_SESSION
        with mock.patch("app.reminders.datetime") as fake_now:
            fake_now.now.return_value = NOW
            fake_now.strptime = datetime.strptime
            token = CHAT_SESSION.set("session-7")
            try:
                result = run_chat_turn(store, connectors, model, cycle, "напомни 15 января в 18:00 оплатить счёт")
            finally:
                CHAT_SESSION.reset(token)
        self.assertEqual(result["outcome"], "done")
        reminders = [item for item in store.list_work_items() if item["title"].startswith("Напоминание:")]
        self.assertEqual(len(reminders), 1)
        self.assertEqual((reminders[0]["reply_channel"], reminders[0]["reply_session"]), ("chat", "session-7"))
        self.assertEqual(reminders[0]["status"], "active")
