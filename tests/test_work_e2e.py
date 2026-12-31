"""End-to-end offline scenario for the work registry and level-1 cycle.

Runs the whole path through the HTTP API in memory with a fake model:
owner creates work, approves scope, enables the cycle, ticks, reads the
journal, and triggers the kill switch. It also checks two boundaries:
remote clients cannot reach the registry, and the draft prompt never carries
the owner's profile.
"""

import asyncio
from dataclasses import replace
from contextlib import closing
import sqlite3
import tempfile
import unittest
from pathlib import Path

import httpx

from app.api import create_app
from app.database import SQLiteStore
from app.settings import Settings

PROFILE_MARKER = "PRIVATE PROFILE MARKER E2E"


class RecordingModel:
    def __init__(self) -> None:
        self.calls: list[list[dict[str, str]]] = []

    def chat(self, messages):
        self.calls.append([dict(message) for message in messages])
        return "Черновик без личных данных"

    def model_available(self) -> bool:
        return True

    def close(self) -> None:
        pass


class WorkEndToEndTests(unittest.TestCase):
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
        self.store.set_profile({"goals": [PROFILE_MARKER], "constraints": [], "preferences": {}})
        self.model = RecordingModel()
        self.app = create_app(self.settings, self.store, self.model)

    def _run(self, scenario):
        async def runner() -> None:
            async with self.app.router.lifespan_context(self.app):
                transport = httpx.ASGITransport(app=self.app)
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
                    await scenario(client)

        asyncio.run(runner())

    def test_owner_runs_global_task_from_approval_to_kill_switch(self) -> None:
        async def scenario(client) -> None:
            # The cycle is on by default; this test starts from an explicit stop.
            await client.put("/v1/work-cycle", json={"enabled": False})
            self.assertEqual((await client.get("/v1/work-cycle")).json()["enabled"], False)

            item = (
                await client.post(
                    "/v1/work-items",
                    json={"origin": "global", "title": "Книги", "goal": "Исправить главу 1", "requested_level": 1, "step_budget": 5},
                )
            ).json()
            await client.post(f"/v1/work-items/{item['id']}/steps", json={"title": "Черновик главы 1", "action_kind": "draft.write_internal"})
            await client.post(f"/v1/work-items/{item['id']}/steps", json={"title": "Запись в журнал", "action_kind": "journal.write"})
            # No handler for publishing: this step stays pending, so the task never counts as finished.
            await client.post(f"/v1/work-items/{item['id']}/steps", json={"title": "Публикация", "action_kind": "external.publish"})
            requested = (await client.post(f"/v1/work-items/{item['id']}/scope-request")).json()
            approval_id = requested["pending_approvals"][0]["id"]
            self.assertEqual((await client.post(f"/v1/work-approvals/{approval_id}/decision", json={"approve": True})).json()["status"], "approved")

            # Ticks do nothing while the cycle is off.
            self.assertEqual((await client.post("/v1/work-cycle/tick?max_steps=3")).json()["status"], "disabled")
            self.assertEqual(self.model.calls, [])

            self.assertEqual((await client.put("/v1/work-cycle", json={"enabled": True})).json()["enabled"], True)
            tick = (await client.post("/v1/work-cycle/tick?max_steps=3")).json()
            self.assertEqual(tick["executed"], 2)

            after = (await client.get(f"/v1/work-items/{item['id']}")).json()
            self.assertEqual(after["status"], "active")
            self.assertEqual(after["steps_used"], 2)
            self.assertTrue(all(step["executed_at"] for step in after["steps"][:2]))
            self.assertIn("Черновик без личных данных", after["steps"][0]["result_text"])

            # The draft prompt carries the task, never the owner's profile.
            self.assertEqual(len(self.model.calls), 1)
            self.assertNotIn(PROFILE_MARKER, str(self.model.calls[0]))
            self.assertIn("Исправить главу 1", str(self.model.calls[0]))

            # The journal records kinds and titles only, never draft text.
            with closing(sqlite3.connect(self.settings.database_path)) as connection:
                journal = " ".join(row[0] + " " + row[1] for row in connection.execute("SELECT event_type, summary FROM journal_entries"))
            self.assertIn("work_step_done", journal)
            self.assertNotIn("Черновик без личных данных", journal)

            stopped = (await client.post("/v1/work-cycle/kill-switch")).json()
            self.assertEqual(stopped["paused_items"], 1)
            self.assertEqual((await client.get("/v1/work-cycle")).json()["enabled"], False)
            self.assertEqual((await client.get(f"/v1/work-items/{item['id']}")).json()["status"], "paused")

        self._run(scenario)

    def test_remote_clients_cannot_reach_the_work_registry(self) -> None:
        async def scenario(client) -> None:
            self.store.set_work_cycle_enabled(False)  # the cycle is on by default; remote calls must not turn it on
            remote = httpx.ASGITransport(app=self.app, client=("10.0.0.7", 40000))
            async with httpx.AsyncClient(transport=remote, base_url="http://127.0.0.1:8000") as outside:
                for method, path in (
                    ("GET", "/v1/work-items"),
                    ("GET", "/v1/work-cycle"),
                    ("PUT", "/v1/work-cycle"),
                    ("POST", "/v1/work-cycle/kill-switch"),
                ):
                    with self.subTest(method=method, path=path):
                        response = await outside.request(method, path, headers={"Host": "127.0.0.1:8000"}, json={"enabled": True} if method == "PUT" else None)
                        self.assertEqual(response.status_code, 403)
            self.assertFalse(self.store.work_cycle_enabled())

        self._run(scenario)


if __name__ == "__main__":
    unittest.main()
