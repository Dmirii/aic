"""Sends after external text need the owner's approval (owner decision 2026-12-31).

- a search, a source read or a mail read earlier in the same task means a send to a recipient
  outside the owner's own Telegram and the mail allowlist waits for one-time owner approval;
- sends to the owner's own Telegram and to the allowlist are not held (the list limits who gets it);
- pending, held, blocked, failed and cancelled earlier steps do not count as a read.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.database import SQLiteStore, _has_external_read_before
from app.task_policy import Decision, decide

SEND_PARAMS = json.dumps({"connector_id": "telegram-owner", "action": "send", "self": True})


class ExternalTextApprovalTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = SQLiteStore(Path(self._tmp.name) / "assistant.sqlite3")
        self.store.initialize()

    def _item_with_steps(self, *kinds_and_params: tuple[str, str | None]) -> tuple[str, list[dict]]:
        item = self.store.create_work_item(
            "Курс", "Курс USD/RUB", origin="user", requested_level=2, step_budget=10
        )
        for index, (kind, params) in enumerate(kinds_and_params, start=1):
            self.store.add_work_step(item["id"], f"Шаг {index}", kind, params)
        return item["id"], self.store.get_work_item(item["id"])["steps"]

    def test_policy_asks_for_approval_after_external_text(self) -> None:
        self.assertIs(decide("external.send_message", 2, owner_self_send=True), Decision.ALLOW)
        # To the owner's own account or the allowlist: no hold, the list decides who gets it.
        self.assertIs(
            decide("external.send_message", 2, owner_self_send=True, read_external=True), Decision.ALLOW
        )
        self.assertIs(
            decide("connector.call", 1, role="send", allowlisted_send=True, read_external=True), Decision.ALLOW
        )
        # Any other recipient after external text: one-time approval.
        self.assertIs(decide("external.send_message", 2, read_external=True), Decision.OWNER_APPROVAL)
        self.assertIs(decide("connector.call", 2, role="send", read_external=True), Decision.OWNER_APPROVAL)
        # Reads are not sends: they stay inside the approved scope.
        self.assertIs(decide("web.search", 2, read_external=True), Decision.ALLOW)

    def test_send_to_a_recipient_outside_the_list_after_web_search_waits_for_owner(self) -> None:
        outside = json.dumps({"connector_id": "telegram-owner", "action": "send", "self": False})
        item_id, steps = self._item_with_steps(
            ("web.search", json.dumps({"query": "курс USD", "max_results": 1})),
            ("external.send_message", outside),
        )
        search, send = steps[0]["id"], steps[1]["id"]
        self.assertEqual(self.store.authorize_step(item_id, search)["decision"], "allow")
        result = self.store.authorize_step(item_id, send, self_send_enabled=True)
        self.assertEqual(result["decision"], "owner_approval")

    def test_owner_send_after_web_search_is_not_held(self) -> None:
        item_id, steps = self._item_with_steps(
            ("web.search", json.dumps({"query": "курс USD", "max_results": 1})),
            ("external.send_message", SEND_PARAMS),
        )
        self.assertEqual(self.store.authorize_step(item_id, steps[0]["id"])["decision"], "allow")
        result = self.store.authorize_step(item_id, steps[1]["id"], self_send_enabled=True)
        self.assertEqual(result["decision"], "allow")

    def test_send_without_an_earlier_read_still_runs_for_the_owner(self) -> None:
        item_id, steps = self._item_with_steps(("external.send_message", SEND_PARAMS))
        result = self.store.authorize_step(item_id, steps[0]["id"], self_send_enabled=True)
        self.assertEqual(result["decision"], "allow")

    def test_steps_that_did_not_read_do_not_count(self) -> None:
        item_id, steps = self._item_with_steps(
            ("web.search", json.dumps({"query": "x", "max_results": 1})),
            ("external.send_message", SEND_PARAMS),
        )
        # The search step is still pending: nothing was read yet.
        with self.store._connection() as connection:
            self.assertFalse(_has_external_read_before(connection, item_id, 2))
        result = self.store.authorize_step(item_id, steps[1]["id"], self_send_enabled=True)
        self.assertEqual(result["decision"], "allow")

    def test_helper_counts_a_mail_read_but_not_a_mail_send(self) -> None:
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        connection.execute(
            "CREATE TABLE work_steps (id TEXT, work_item_id TEXT, position INTEGER, action_kind TEXT,"
            " params_json TEXT, status TEXT)"
        )
        rows = [
            ("a", "w", 1, "connector.call", json.dumps({"role": "search"}), "done"),
            ("b", "w", 2, "connector.call", json.dumps({"role": "send"}), "done"),
        ]
        connection.executemany("INSERT INTO work_steps VALUES (?,?,?,?,?,?)", rows)
        self.assertTrue(_has_external_read_before(connection, "w", 3))
        connection.execute("UPDATE work_steps SET params_json = ? WHERE id = 'a'", (json.dumps({"role": "send"}),))
        self.assertFalse(_has_external_read_before(connection, "w", 3))


if __name__ == "__main__":
    unittest.main()
