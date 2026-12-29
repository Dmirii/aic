"""Каталог источников для шагов задач и правила отправки (owner decision 28.12.2026).

Шаблона, который читает один именованный источник, больше нет (принцип глобальности). Здесь проверяется общая часть:
какие коннекторы можно читать, и что отправка требует одобрения, если не владельцу.
"""

from __future__ import annotations

import unittest

from app.connectors import CallableConnector, ConnectorRegistry, TelegramOwnerConnector, cbr_rates_connector
from app.goal_planner import source_listing
from app.task_policy import Decision, TaskLevel, decide
from tests.test_daily_rates import CBR_XML

OWNER_CHAT = 111


def _registry(*, telegram: bool = True, self_send: bool = True, sender=None) -> ConnectorRegistry:
    registry = ConnectorRegistry()
    registry.register(cbr_rates_connector(lambda url: CBR_XML))
    if telegram:
        registry.register(
            TelegramOwnerConnector(
                sender or (lambda chat, text: None), frozenset({OWNER_CHAT}), lambda: True, self_send_enabled=self_send
            )
        )
    return registry


class SourceCatalogueTests(unittest.TestCase):
    def test_readable_sources_list_actions_and_their_parameters(self) -> None:
        rows = {(r["connector_id"], r["action"]): r for r in _registry().read_sources()}
        self.assertIn(("cbr-rates", "rate"), rows)
        self.assertEqual(rows[("cbr-rates", "rate")]["role"], "read")
        self.assertIn("currency", rows[("cbr-rates", "rate")]["params"])

    def test_channels_and_sends_are_never_sources(self) -> None:
        registry = _registry()
        self.assertFalse(any(r["connector_id"] == "telegram-owner" for r in registry.read_sources()))
        self.assertIsNone(registry.source_params("telegram-owner", "send"))

    def test_unavailable_connector_is_not_offered(self) -> None:
        registry = ConnectorRegistry()
        registry.register(
            CallableConnector(
                "cbr-rates",
                "Курсы ЦБ РФ",
                "source",
                {"rate": lambda params: {}},
                lambda: False,
                param_hints={"rate": {"currency": "код валюты"}},
            )
        )
        self.assertEqual(registry.read_sources(), [])

    def test_source_listing_gives_the_model_names_and_hints_only(self) -> None:
        text = source_listing(_registry().read_sources())
        self.assertIn("cbr-rates", text)
        self.assertIn("currency", text)
        self.assertNotIn("telegram", text.lower())
        self.assertEqual(source_listing([]), "Источники: нет доступных.")


class PolicyForSendTests(unittest.TestCase):
    def test_send_to_self_needs_only_draft_scope_when_the_setting_is_on(self) -> None:
        self.assertIs(decide("connector.call", TaskLevel.DRAFT, owner_self_send=True, role="send"), Decision.ALLOW)

    def test_send_without_the_setting_needs_a_step_approval(self) -> None:
        self.assertIs(
            decide("connector.call", TaskLevel.CONFIRMED_ACTION, owner_self_send=False, role="send"), Decision.OWNER_APPROVAL
        )

    def test_read_runs_inside_the_approved_scope(self) -> None:
        self.assertIs(decide("connector.call", TaskLevel.CONFIRMED_ACTION, role="read"), Decision.ALLOW)
        self.assertIs(decide("connector.call", 0, role="read"), Decision.OWNER_APPROVAL)


