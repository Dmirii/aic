"""Mail as a task step: sending to the owner's mail allowlist (owner decision 2026-12-29).

- a send step accepts only an allowlisted recipient, a one-line subject and a safe template;
- the policy lets such a step run inside the approved draft scope, with no approval per letter;
- the mail adapter refuses a recipient outside the list and a send past the daily limit;
- a task run sends the rendered text once and marks the step done.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from app.connectors import ConnectorRegistry, ConnectorUnavailable, MailAllowlistConnector
from app.database import SQLiteStore
from app.mailru_adapter import MailruMailboxAdapter
from app.task_policy import Decision, decide
from app.work_cycle import WorkCycle

OWNER = "dimaa@dimaa.ru"


class FakeModel:
    def chat(self, messages):
        return "unused"

    def model_available(self) -> bool:
        return True

    def close(self) -> None:
        pass


class MailSendStepTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = SQLiteStore(Path(self._tmp.name) / "assistant.sqlite3")
        self.store.initialize()
        self.store.set_work_cycle_enabled(True)
        self.sent: list[tuple[str, str, str]] = []
        self.registry = ConnectorRegistry()
        self.registry.register(
            MailAllowlistConnector(
                lambda recipient, subject, text: self.sent.append((recipient, subject, text)),
                frozenset({OWNER}),
                lambda: True,
            )
        )

    def _step_params(self, **overrides) -> dict:
        params = {
            "connector_id": "mailru-send",
            "action": "send",
            "recipient": OWNER,
            "subject": "Курс",
            "template": "Курс USD/RUB на сегодня",
        }
        params.update(overrides)
        return params

    def test_send_step_accepts_only_the_allowlisted_recipient(self) -> None:
        canonical = self.registry.check_step("connector.call", self._step_params(recipient=OWNER.upper()))
        self.assertEqual(canonical["recipient"], OWNER)
        self.assertIs(canonical["allowlisted"], True)
        with self.assertRaises(ValueError):
            self.registry.check_step("connector.call", self._step_params(recipient="someone@example.com"))

    def test_send_step_refuses_a_two_line_subject_and_a_placeholder_misuse(self) -> None:
        with self.assertRaises(ValueError):
            self.registry.check_step("connector.call", self._step_params(subject="Курс\nспам"))
        with self.assertRaises(ValueError):
            self.registry.check_step("connector.call", self._step_params(template="{a.b.c}}"))

    def test_policy_lets_an_allowlisted_mail_step_run_without_a_letter_approval(self) -> None:
        self.assertIs(
            decide("connector.call", 1, False, role="send", allowlisted_send=True), Decision.ALLOW
        )
        # Without the list flag a send needs the confirmed-action level and a per-step approval.
        self.assertIs(
            decide("connector.call", 2, False, role="send", allowlisted_send=False), Decision.OWNER_APPROVAL
        )
        # Reads are unaffected by the flag.
        self.assertIs(decide("connector.call", 2, False, role="search", allowlisted_send=True), Decision.ALLOW)

    def test_connector_refuses_a_recipient_outside_the_list_at_run_time(self) -> None:
        # The registry reports every connector failure as one short code, so the reason never leaks.
        with self.assertRaises(ConnectorUnavailable):
            self.registry.run("mailru-send", "send", {"recipient": "x@example.com", "subject": "s", "text": "t"})
        self.assertEqual(self.sent, [])

    def test_adapter_refuses_outside_recipient_and_counts_the_daily_limit(self) -> None:
        adapter = MailruMailboxAdapter.__new__(MailruMailboxAdapter)
        calls: list[str] = []
        reserved: list[int] = []

        class Store:
            def reserve_mail_outbound(self, request_id, contact_hash, max_per_day):
                if len(reserved) >= max_per_day:
                    return None
                reserved.append(1)
                return len(reserved)

        adapter._allowed_recipients = frozenset({OWNER})
        adapter._settings = SimpleNamespace(mailru_max_automated_emails_per_day=1)
        adapter._store = Store()
        adapter._send_text_email = lambda recipient, subject, text: calls.append(recipient)
        adapter._complete_outbound = lambda outbound_id, success: None

        with self.assertRaises(PermissionError):
            adapter.send_allowlisted("x@example.com", "s", "t")
        adapter.send_allowlisted(OWNER, "s", "t")
        with self.assertRaises(RuntimeError):
            adapter.send_allowlisted(OWNER, "s", "t")
        self.assertEqual(calls, [OWNER])

    def test_task_run_sends_the_rendered_text_once_and_finishes_the_step(self) -> None:
        item = self.store.create_work_item("Курс", "Отправить курс", origin="user", requested_level=1, step_budget=5)
        # The step is stored in its checked form, as the planner does: it carries the role and the list flag.
        canonical = self.registry.check_step("connector.call", self._step_params())
        self.store.add_work_step(item["id"], "Отправить по почте", "connector.call", json.dumps(canonical, ensure_ascii=False))
        result = WorkCycle(self.store, FakeModel(), connectors=self.registry).tick(3)
        self.assertEqual(result["executed"], 1)
        self.assertEqual(len(self.sent), 1)
        recipient, subject, text = self.sent[0]
        self.assertEqual(recipient, OWNER)
        self.assertEqual(text, "Курс USD/RUB на сегодня")
        self.assertIn(item["id"][:8], subject)
        steps = self.store.get_work_item(item["id"])["steps"]
        self.assertEqual([s["status"] for s in steps], ["done"])


if __name__ == "__main__":
    unittest.main()
