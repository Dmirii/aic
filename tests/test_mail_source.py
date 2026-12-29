"""Mail.ru as a read-only source for tasks (owner decision 2026-12-29).

- the planner sees the Mail.ru search action with a parameter hint;
- a search step is accepted with a short query and refused with an empty or too long one;
- the mailbox offers no send action as a source: a send step is refused by the registry;
- the search runs through the registry handler and returns only what the handler gives.
"""

from __future__ import annotations

import unittest

from app.connectors import CallableConnector, ConnectorRegistry, MAX_QUERY_CHARS


class MailSourceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.calls: list[str] = []

        def search(query: str) -> list[dict[str, str]]:
            self.calls.append(query)
            return [{"from": "dimaa@dimaa.ru", "subject": "Счёт", "text": "Оплата до пятницы"}]

        self.registry = ConnectorRegistry()
        self.registry.register(
            CallableConnector(
                "mailru",
                "Почта Mail.ru (только поиск по разрешённым отправителям, только текст)",
                "source",
                {"search": lambda params: search(params["query"])},
                lambda: True,
                param_hints={"search": {"query": "короткая фраза для поиска в недавних письмах"}},
            )
        )

    def test_planner_sees_mailru_search_with_its_parameter_hint(self) -> None:
        rows = [row for row in self.registry.read_sources() if row["connector_id"] == "mailru"]
        self.assertEqual([row["action"] for row in rows], ["search"])
        self.assertIn("query", rows[0]["params"])

    def test_search_step_is_accepted_and_refused_when_invalid(self) -> None:
        canonical = self.registry.check_step("connector.call", {"connector_id": "mailru", "action": "search", "query": "счёт"})
        self.assertNotEqual(canonical["role"], "send")
        with self.assertRaises(ValueError):
            self.registry.check_step("connector.call", {"connector_id": "mailru", "action": "search", "query": ""})
        with self.assertRaises(ValueError):
            self.registry.check_step(
                "connector.call",
                {"connector_id": "mailru", "action": "search", "query": "а" * (MAX_QUERY_CHARS + 1)},
            )

    def test_mailbox_cannot_send_as_a_source(self) -> None:
        with self.assertRaises(ValueError):
            self.registry.check_step(
                "connector.call",
                {"connector_id": "mailru", "action": "send", "chat_id": 1, "template": "тест"},
            )

    def test_search_runs_through_the_registry_and_returns_the_handler_result(self) -> None:
        result = self.registry.run("mailru", "search", {"query": "счёт"})
        self.assertEqual(self.calls, ["счёт"])
        self.assertEqual(result[0]["subject"], "Счёт")


if __name__ == "__main__":
    unittest.main()
