"""Generic connector.call step: the connector's declared role decides what happens (2026-12-28)."""

import unittest

from app.connectors import (
    READ_ROLE,
    SEARCH_ROLE,
    SEND_ROLE,
    ConnectorRegistry,
    action_role,
)
from app.task_policy import ACTION_RULES, EXECUTABLE_KINDS, TaskLevel


class ActionRoleTests(unittest.TestCase):
    def test_roles_follow_action_names(self) -> None:
        self.assertEqual(action_role("send"), SEND_ROLE)
        self.assertEqual(action_role("search"), SEARCH_ROLE)
        self.assertEqual(action_role("read_inbox"), READ_ROLE)
        self.assertEqual(action_role("anything_else"), READ_ROLE)


class ConnectorCallPolicyTests(unittest.TestCase):
    def test_connector_call_is_executable_and_needs_approval(self) -> None:
        self.assertIn("connector.call", EXECUTABLE_KINDS)
        self.assertEqual(ACTION_RULES["connector.call"].min_level, TaskLevel.CONFIRMED_ACTION)


class ConnectorCallValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = ConnectorRegistry()

    def test_unknown_connector_or_action_is_refused(self) -> None:
        self.assertIsNone(self.registry.action_role_for("no-such", "send"))
        with self.assertRaises(ValueError):
            self.registry.check_step("connector.call", {"connector_id": "no-such", "action": "send"})

    def test_missing_parameters_are_refused(self) -> None:
        with self.assertRaises(ValueError):
            self.registry.check_step("connector.call", None)


if __name__ == "__main__":
    unittest.main()
