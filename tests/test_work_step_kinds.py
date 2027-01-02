# Copyright 2026 Dmitrii. Licensed under the Apache License, Version 2.0.
"""The owner's step form is built from GET /v1/work-step-kinds; it must match server validation."""

import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app.api import create_app
from app.connectors import SEND_ACTION, STEP_KINDS_WITH_PARAMS, ConnectorRegistry
from app.database import SQLiteStore
from app.settings import Settings
from app.task_policy import is_known_action

USER_KINDS = {
    "file.write_task",
    "web.search",
    "source.read_connector",
    "memory.task_write",
    "external.send_message",
    "draft.write_internal",
    "journal.write",
    "memory.propose",
    "spend.any",
    "automation.run_recurring",
}


class StepKindCatalogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.catalog = {kind["kind"]: kind for kind in ConnectorRegistry().step_kind_catalog()}

    def test_s1_catalog_covers_every_user_facing_kind(self) -> None:
        self.assertEqual(set(self.catalog), USER_KINDS)
        for kind in USER_KINDS:
            self.assertTrue(is_known_action(kind), kind)

    def test_s2_fields_cover_what_validation_requires(self) -> None:
        required = {
            "web.search": {"query"},
            "file.write_task": {"file_name", "content"},
            "draft.write_internal": set(),
            "source.read_connector": {"connector_id", "action"},
            "memory.task_write": {"key", "connector_id", "action"},
            "external.send_message": {"connector_id", "action", "chat_id", "template"},
        }
        # connector.call is the generic kind for the planner; the owner's form lists only hand-picked kinds.
        # app.run is proposed by the model only (roadmap 18), so it is not in the owner's form either.
        # web.read is proposed by the model only (not in the owner's form); its checks are in test_web_read.py.
        # web.read and reminder.create are proposed by the model only; their checks are in their own tests.
        self.assertEqual(set(required) | {"connector.call", "app.run", "web.read", "reminder.create"}, STEP_KINDS_WITH_PARAMS)
        for kind, names in required.items():
            with self.subTest(kind=kind):
                fields = {field["name"] for field in self.catalog[kind]["fields"]}
                self.assertTrue(names <= fields, names - fields)

    def test_s3_fixed_send_action_and_no_example_wording(self) -> None:
        send = {field["name"]: field for field in self.catalog["external.send_message"]["fields"]}
        self.assertEqual(send["action"]["type"], "fixed")
        self.assertEqual(send["action"]["value"], SEND_ACTION)
        text = repr(self.catalog)
        for example in ("USD", "usd_rub", "rate_rub", "cbr-rates", "telegram-owner"):
            self.assertNotIn(example, text)

    def test_s4_unavailable_kinds_are_marked_with_reason(self) -> None:
        for kind in ("spend.any", "automation.run_recurring"):
            with self.subTest(kind=kind):
                self.assertFalse(self.catalog[kind]["available"])
                self.assertTrue(self.catalog[kind]["reason"])
        self.assertFalse(self.catalog["web.search"]["available"])
        self.assertEqual(self.catalog["web.search"]["reason"], "Нет подключённых источников.")

    def test_s5_endpoint_returns_the_catalog(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(Path(tmp) / "assistant.sqlite3")
            store.initialize()
            app = create_app(Settings.from_env(), store=store)
            client = TestClient(app, client=("127.0.0.1", 50000), base_url="http://127.0.0.1:8000")
            response = client.get("/v1/work-step-kinds")
        self.assertEqual(response.status_code, 200)
        kinds = {kind["kind"] for kind in response.json()["kinds"]}
        self.assertEqual(kinds, USER_KINDS)


if __name__ == "__main__":
    unittest.main()
