import tempfile
import unittest
from pathlib import Path

from app.database import SQLiteStore
from app.task_policy import Decision, decide


class TaskPolicyTests(unittest.TestCase):
    def test_unknown_action_is_denied(self) -> None:
        self.assertIs(decide("shell.exec", 3, True), Decision.DENY)

    def test_self_change_is_only_proposed(self) -> None:
        self.assertIs(decide("self.change_model", 3, True), Decision.PROPOSE_ONLY)

    def test_unapproved_scope_requires_owner(self) -> None:
        self.assertIs(decide("draft.write_internal", 0), Decision.OWNER_APPROVAL)

    def test_internal_draft_runs_inside_approved_scope(self) -> None:
        self.assertIs(decide("draft.write_internal", 1), Decision.ALLOW)

    def test_external_send_always_needs_per_action_approval(self) -> None:
        self.assertIs(decide("external.send_message", 2), Decision.OWNER_APPROVAL)
        self.assertIs(decide("external.send_message", 2, action_approved=True), Decision.ALLOW)

    def test_task_approved_below_required_level_is_denied(self) -> None:
        self.assertIs(decide("automation.run_recurring", 2, True), Decision.DENY)


class WorkRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = SQLiteStore(Path(self._tmp.name) / "assistant.sqlite3")
        self.store.initialize()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _item(self, **overrides):
        params = dict(origin="global", requested_level=1, step_budget=5)
        params.update(overrides)
        return self.store.create_work_item("Задача", "Цель", **params)

    def test_global_goal_waits_for_owner_scope_and_budget_is_enforced(self) -> None:
        item = self._item(step_budget=2)
        self.assertEqual(item["status"], "draft")
        self.store.add_work_step(item["id"], "Черновик", "draft.write_internal")
        step_id = self.store.get_work_item(item["id"])["steps"][0]["id"]
        self.assertEqual(self.store.authorize_step(item["id"], step_id)["reason"], "item_not_active")

        pending = self.store.request_work_item_scope(item["id"])
        self.assertEqual(pending["status"], "awaiting_approval")
        approval_id = pending["pending_approvals"][0]["id"]
        self.store.decide_owner_approval(approval_id, True)
        self.assertEqual(self.store.get_work_item(item["id"])["status"], "active")

        self.assertEqual(self.store.authorize_step(item["id"], step_id)["decision"], "allow")
        self.assertEqual(self.store.authorize_step(item["id"], step_id)["decision"], "allow")
        third = self.store.authorize_step(item["id"], step_id)
        self.assertEqual(third["reason"], "budget_exhausted")
        self.assertEqual(self.store.get_work_item(item["id"])["status"], "paused")

    def test_rejected_scope_returns_item_to_draft(self) -> None:
        item = self._item()
        self.store.add_work_step(item["id"], "Шаг", "journal.write")
        approval = self.store.request_work_item_scope(item["id"])["pending_approvals"][0]
        self.store.decide_owner_approval(approval["id"], False)
        refreshed = self.store.get_work_item(item["id"])
        self.assertEqual(refreshed["status"], "draft")
        self.assertEqual(refreshed["approved_level"], 0)

    def test_aic_level_one_work_is_standing_and_external_send_still_asks(self) -> None:
        item = self._item(origin="aic", requested_level=2)
        self.assertEqual(item["status"], "active")
        self.assertEqual(item["approved_level"], 2)
        self.store.add_work_step(item["id"], "Отправить письмо", "external.send_message")
        step_id = self.store.get_work_item(item["id"])["steps"][0]["id"]

        result = self.store.authorize_step(item["id"], step_id)
        self.assertEqual(result["decision"], "owner_approval")
        self.store.decide_owner_approval(result["approval_id"], True)

        self.assertEqual(self.store.authorize_step(item["id"], step_id)["decision"], "allow")
        # The one-time approval is consumed, so the next send asks again.
        self.assertEqual(self.store.authorize_step(item["id"], step_id)["decision"], "owner_approval")

    def test_aic_level_three_needs_owner_scope(self) -> None:
        item = self._item(origin="aic", requested_level=3)
        self.assertEqual(item["status"], "draft")

    def test_self_change_creates_proposal_not_execution(self) -> None:
        item = self._item(origin="aic", requested_level=1)
        self.store.add_work_step(item["id"], "Поменять модель", "self.change_model")
        step_id = self.store.get_work_item(item["id"])["steps"][0]["id"]
        result = self.store.authorize_step(item["id"], step_id)
        self.assertEqual(result["decision"], "propose_only")
        pending = self.store.get_work_item(item["id"])["pending_approvals"]
        self.assertEqual(pending[0]["kind"], "self_change_proposal")
        self.assertEqual(self.store.get_work_item(item["id"])["steps_used"], 0)

    def test_self_originated_capacity_is_bounded(self) -> None:
        for _ in range(3):
            self._item(origin="aic", requested_level=1)
        with self.assertRaises(ValueError):
            self._item(origin="aic", requested_level=1)
        # Global goals are not counted against the self-originated capacity.
        self.assertEqual(self._item(origin="global", requested_level=1)["status"], "draft")

    def test_unknown_action_kind_and_bad_budget_are_rejected(self) -> None:
        item = self._item()
        with self.assertRaises(ValueError):
            self.store.add_work_step(item["id"], "x", "shell.exec")
        with self.assertRaises(ValueError):
            self._item(step_budget=0)
        with self.assertRaises(ValueError):
            self._item(origin="unknown")

    def test_cancel_closes_pending_approvals(self) -> None:
        item = self._item()
        self.store.add_work_step(item["id"], "Шаг", "journal.write")
        self.store.request_work_item_scope(item["id"])
        cancelled = self.store.set_work_item_status(item["id"], "cancel")
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(cancelled["pending_approvals"], [])


if __name__ == "__main__":
    unittest.main()
