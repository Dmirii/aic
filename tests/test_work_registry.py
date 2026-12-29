import asyncio
from dataclasses import replace
import tempfile
import unittest
from pathlib import Path

import httpx

from app.api import create_app
from app.database import SQLiteStore
from app.settings import Settings
from app.task_policy import Decision, decide


class _NoModel:
    def chat(self, messages):  # pragma: no cover - never called by registry routes
        raise AssertionError("registry routes must not call the model")

    def model_available(self) -> bool:
        return True

    def close(self) -> None:
        pass


class TaskPolicyTests(unittest.TestCase):
    def test_unknown_action_is_denied(self) -> None:
        self.assertIs(decide("shell.exec", 3, True), Decision.DENY)

    def test_self_change_is_only_proposed(self) -> None:
        self.assertIs(decide("self.change_model", 3, True), Decision.PROPOSE_ONLY)

    def test_unapproved_scope_requires_owner(self) -> None:
        self.assertIs(decide("draft.write_internal", 0), Decision.OWNER_APPROVAL)

    def test_internal_draft_runs_inside_approved_scope(self) -> None:
        self.assertIs(decide("draft.write_internal", 1), Decision.ALLOW)

    def test_external_send_runs_inside_approved_scope(self) -> None:
        # Owner decision 2026-12-22: per-action approval for external messages and spending was removed.
        self.assertIs(decide("external.send_message", 2), Decision.ALLOW)
        self.assertIs(decide("spend.any", 2), Decision.ALLOW)
        self.assertIs(decide("external.send_message", 1), Decision.DENY)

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
        self.store.add_work_step(item["id"], "Черновик 1", "draft.write_internal")
        self.store.add_work_step(item["id"], "Черновик 2", "draft.write_internal")
        self.store.add_work_step(item["id"], "Черновик 3", "draft.write_internal")
        step_id, second_id, third_id = [step["id"] for step in self.store.get_work_item(item["id"])["steps"]]
        self.assertEqual(self.store.authorize_step(item["id"], step_id)["reason"], "item_not_active")

        pending = self.store.request_work_item_scope(item["id"])
        self.assertEqual(pending["status"], "awaiting_approval")
        approval_id = pending["pending_approvals"][0]["id"]
        self.store.decide_owner_approval(approval_id, True)
        self.assertEqual(self.store.get_work_item(item["id"])["status"], "active")

        self.assertEqual(self.store.authorize_step(item["id"], step_id)["decision"], "allow")
        # One step, one authorization: a second call for the same step is refused and counts nothing.
        self.assertEqual(self.store.authorize_step(item["id"], step_id)["reason"], "step_not_pending")
        self.assertEqual(self.store.authorize_step(item["id"], second_id)["decision"], "allow")
        third = self.store.authorize_step(item["id"], third_id)
        self.assertEqual(third["reason"], "budget_exhausted")
        self.assertEqual(self.store.get_work_item(item["id"])["status"], "paused")

    def test_rejected_scope_cancels_the_plan_and_its_steps(self) -> None:
        # A rejected plan is cancelled, not kept as a draft (owner decision 2026-12-29).
        item = self._item()
        self.store.add_work_step(item["id"], "Шаг", "journal.write")
        approval = self.store.request_work_item_scope(item["id"])["pending_approvals"][0]
        self.store.decide_owner_approval(approval["id"], False)
        refreshed = self.store.get_work_item(item["id"])
        self.assertEqual(refreshed["status"], "cancelled")
        self.assertEqual(refreshed["error_code"], "rejected_by_owner")
        self.assertEqual(refreshed["approved_level"], 0)
        self.assertEqual([step["status"] for step in refreshed["steps"]], ["cancelled"])

    def test_aic_level_two_work_runs_inside_core_scope_without_per_action_prompt(self) -> None:
        item = self._item(origin="aic", requested_level=2)
        self.assertEqual(item["status"], "active")
        self.assertEqual(item["approved_level"], 2)
        self.store.add_work_step(item["id"], "Отправить письмо", "external.send_message")
        step_id = self.store.get_work_item(item["id"])["steps"][0]["id"]
        self.assertEqual(self.store.authorize_step(item["id"], step_id)["decision"], "allow")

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


class WorkRegistryApiTests(unittest.TestCase):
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
        self.app = create_app(self.settings, self.store, _NoModel())

    def _run(self, scenario):
        async def runner() -> None:
            async with self.app.router.lifespan_context(self.app):
                transport = httpx.ASGITransport(app=self.app)
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
                    await scenario(client)

        asyncio.run(runner())

    def test_owner_flow_over_api_respects_policy(self) -> None:
        async def scenario(client) -> None:
            created = await client.post(
                "/v1/work-items",
                json={"origin": "global", "title": "Книги", "goal": "Исправить серию", "requested_level": 1},
            )
            self.assertEqual(created.status_code, 201)
            item_id = created.json()["id"]
            self.assertEqual(created.json()["status"], "draft")

            step = await client.post(
                f"/v1/work-items/{item_id}/steps",
                json={"title": "Черновик главы", "action_kind": "draft.write_internal"},
            )
            self.assertEqual(step.status_code, 201)
            step_id = step.json()["steps"][0]["id"]

            requested = await client.post(f"/v1/work-items/{item_id}/scope-request")
            self.assertEqual(requested.json()["status"], "awaiting_approval")
            approval_id = requested.json()["pending_approvals"][0]["id"]
            decided = await client.post(f"/v1/work-approvals/{approval_id}/decision", json={"approve": True})
            self.assertEqual(decided.json()["status"], "approved")

            allowed = await client.post(f"/v1/work-items/{item_id}/steps/{step_id}/authorize")
            self.assertEqual(allowed.json()["decision"], "allow")

            proposal = await client.post(
                f"/v1/work-items/{item_id}/steps",
                json={"title": "Сменить модель", "action_kind": "self.change_model"},
            )
            proposal_step = proposal.json()["steps"][1]["id"]
            result = await client.post(f"/v1/work-items/{item_id}/steps/{proposal_step}/authorize")
            self.assertEqual(result.json()["decision"], "propose_only")

            unknown = await client.post(
                f"/v1/work-items/{item_id}/steps", json={"title": "Shell", "action_kind": "shell.exec"}
            )
            self.assertEqual(unknown.status_code, 422)

            paused = await client.post(f"/v1/work-items/{item_id}/pause")
            self.assertEqual(paused.json()["status"], "paused")
            missing = await client.get("/v1/work-items/does-not-exist")
            self.assertEqual(missing.status_code, 404)

        self._run(scenario)

    def test_api_rejects_unknown_origin_and_extra_fields(self) -> None:
        async def scenario(client) -> None:
            bad_origin = await client.post(
                "/v1/work-items",
                json={"origin": "root", "title": "x", "goal": "y", "requested_level": 1},
            )
            self.assertEqual(bad_origin.status_code, 422)
            extra = await client.post(
                "/v1/work-items",
                json={"origin": "user", "title": "x", "goal": "y", "requested_level": 1, "approved": True},
            )
            self.assertEqual(extra.status_code, 422)
            level_four = await client.post(
                "/v1/work-items",
                json={"origin": "aic", "title": "x", "goal": "y", "requested_level": 4},
            )
            self.assertEqual(level_four.status_code, 422)

        self._run(scenario)


if __name__ == "__main__":
    unittest.main()
