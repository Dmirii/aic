from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from app.artifacts import ArtifactStore
from app.connectors import SEND_ACTION, ConnectorRegistry, TelegramOwnerConnector
from app.database import SQLiteStore
from app.database import _is_owner_self_send
from app.task_policy import Decision, decide
from app.work_cycle import WorkCycle


class _NoModel:
    def generate(self, *args, **kwargs):  # the send step never calls the model
        raise AssertionError("model must not be called")


def _owner_connector(self_send_enabled: bool) -> TelegramOwnerConnector:
    return TelegramOwnerConnector(
        lambda chat_id, text: None,
        frozenset({111}),
        lambda: True,
        self_send_enabled=self_send_enabled,
    )


class SelfSendPolicyTests(unittest.TestCase):
    def test_self_send_needs_only_draft_scope_when_enabled(self) -> None:
        self.assertIs(decide("external.send_message", 1, owner_self_send=True), Decision.ALLOW)

    def test_other_sends_keep_confirmed_scope(self) -> None:
        self.assertIs(decide("external.send_message", 1), Decision.DENY)
        self.assertIs(decide("external.send_message", 2), Decision.ALLOW)

    def test_unapproved_task_still_waits_for_owner(self) -> None:
        self.assertIs(decide("external.send_message", 0, owner_self_send=True), Decision.OWNER_APPROVAL)

    def test_flag_does_not_change_other_kinds(self) -> None:
        self.assertIs(decide("web.search", 1, owner_self_send=True), Decision.DENY)

    def test_step_flag_is_read_only_when_true(self) -> None:
        self.assertTrue(_is_owner_self_send({"params_json": '{"self": true, "chat_id": 111}'}))
        self.assertFalse(_is_owner_self_send({"params_json": '{"chat_id": 111}'}))
        self.assertFalse(_is_owner_self_send({"params_json": '{"self": "yes"}'}))
        self.assertFalse(_is_owner_self_send({"params_json": "not json"}))
        self.assertFalse(_is_owner_self_send({"params_json": None}))


class SelfSendConnectorTests(unittest.TestCase):
    def test_owner_send_step_is_marked_as_self(self) -> None:
        registry = ConnectorRegistry()
        registry.register(_owner_connector(True))
        canonical = registry.check_step(
            "external.send_message",
            {"connector_id": "telegram-owner", "action": SEND_ACTION, "chat_id": 111, "template": "привет"},
        )
        self.assertIs(canonical["self"], True)

    def test_setting_is_exposed_by_registry(self) -> None:
        on = ConnectorRegistry()
        on.register(_owner_connector(True))
        off = ConnectorRegistry()
        off.register(_owner_connector(False))
        self.assertTrue(on.self_send_enabled)
        self.assertFalse(off.self_send_enabled)
        self.assertFalse(ConnectorRegistry().self_send_enabled)


class SelfSendEndToEndTests(unittest.TestCase):
    """A draft-level task sends one message to the owner; the setting decides whether that needs confirmation."""

    def _run(self, setting_enabled: bool) -> list[tuple[int, str]]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        store = SQLiteStore(root / "assistant.sqlite3")
        store.initialize()
        sent: list[tuple[int, str]] = []
        registry = ConnectorRegistry()
        registry.register(
            TelegramOwnerConnector(
                lambda chat, text: sent.append((chat, text)),
                frozenset({111}),
                lambda: True,
                self_send_enabled=setting_enabled,
            )
        )
        cycle = WorkCycle(
            store,
            _NoModel(),
            connectors=registry,
            artifacts=ArtifactStore(store, root=root / "artifacts"),
            clock=lambda: datetime(2026, 12, 21, 9, 0).astimezone(),
        )
        store.set_work_cycle_enabled(True)
        item = store.create_work_item("Привет себе", "Одно сообщение", origin="global", requested_level=1, step_budget=5)
        canonical = registry.check_step(
            "external.send_message",
            {"connector_id": "telegram-owner", "action": SEND_ACTION, "chat_id": 111, "template": "Готово"},
        )
        store.add_work_step(item["id"], "Отправить себе", "external.send_message", json.dumps(canonical))
        store.request_work_item_scope(item["id"])
        approval = store.get_work_item(item["id"])["pending_approvals"][0]
        store.decide_owner_approval(approval["id"], True)
        cycle.tick(1)
        return sent

    def test_enabled_setting_sends_to_owner_at_draft_scope(self) -> None:
        sent = self._run(True)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0], 111)
        # Owner format (2026-12-28): "Задача (id): результат" with the 8-character task id.
        self.assertRegex(sent[0][1], r"^Задача \([0-9a-f]{8}\): Готово$")

    def test_disabled_setting_requires_confirmation_first(self) -> None:
        self.assertEqual(self._run(False), [])


if __name__ == "__main__":
    unittest.main()
