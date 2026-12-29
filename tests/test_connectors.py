"""Tests for the universal read-only connector registry, artifacts and step outcomes.

  C1 the registry accepts only the read-only action vocabulary
  C2 step parameters are validated when the step is created
  C3 web search fans out to every web connector and reports per-connector status
  C4 a failing connector never leaks its message into the journal or the step
  C5 raw results become owner-only artifacts; the journal stores codes and summaries only
  C6 a second tick never repeats a finished connector step
  C7 expired artifacts are deleted and marked, and cleanup runs on every tick
  C8 a step at approved level 1 is held and no connector is called
  C9 oversized results are refused instead of being truncated silently
  C10 the connector list reports availability without secrets or hosts
  C11 the HTTP API validates step parameters and lists connectors
"""

import asyncio
import json
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

import httpx

from app.api import create_app
from app.artifacts import MAX_ARTIFACT_BYTES, ArtifactStore
from app.connectors import CallableConnector, ConnectorRegistry, ConnectorUnavailable, search_provider_connector
from app.database import SQLiteStore
from app.search_provider import SearchRequest, SearchResponse, SearchResult
from app.settings import Settings
from app.work_cycle import WorkCycle

SECRET = "SECRET-PROVIDER-DETAIL-XYZ"
RAW_MARKER = "RAW-RESULT-MARKER-QWERTY"


class FakeModel:
    def chat(self, messages):
        return "черновик"

    def model_available(self) -> bool:
        return True

    def close(self) -> None:
        pass


def _ok_web(connector_id: str = "web-a"):
    def search(params):
        return [{"title": RAW_MARKER, "url": "https://example.test/a", "snippet": "s"}]

    return CallableConnector(connector_id, "Web A", "web", {"search": search}, lambda: True)


def _failing_web(connector_id: str = "web-b"):
    def search(params):
        raise RuntimeError(SECRET)

    return CallableConnector(connector_id, "Web B", "web", {"search": search}, lambda: True)


class ConnectorRegistryTests(unittest.TestCase):
    def test_c1_registry_rejects_write_actions_bad_ids_and_duplicates(self) -> None:
        registry = ConnectorRegistry()
        with self.assertRaises(ValueError):
            registry.register(CallableConnector("mail", "Mail", "source", {"send": lambda p: None}, lambda: True))
        with self.assertRaises(ValueError):
            registry.register(CallableConnector("Bad Id!", "X", "source", {"search": lambda p: None}, lambda: True))
        with self.assertRaises(ValueError):
            registry.register(CallableConnector("x", "X", "publish", {"search": lambda p: None}, lambda: True))
        registry.register(CallableConnector("mail", "Mail", "source", {"search": lambda p: []}, lambda: True))
        with self.assertRaises(ValueError):
            registry.register(CallableConnector("mail", "Mail again", "source", {"search": lambda p: []}, lambda: True))

    def test_c10_describe_reports_availability_without_secrets(self) -> None:
        registry = ConnectorRegistry()
        registry.register(CallableConnector("mail", "Почта", "source", {"search": lambda p: []}, lambda: False))
        rows = registry.describe()
        self.assertEqual(rows, [{"connector_id": "mail", "label": "Почта", "capability": "source",
                                 "actions": ["search"], "available": False}])
        self.assertNotIn("host", str(rows).lower())


class StepValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = ConnectorRegistry()
        self.registry.register(_ok_web())
        self.registry.register(CallableConnector("disk", "Disk", "source",
                                                 {"list": lambda p: [], "read": lambda p: {}}, lambda: True))

    def test_c2_web_search_requires_a_bounded_query(self) -> None:
        self.assertEqual(self.registry.check_step("web.search", {"query": " погода "}),
                         {"query": "погода", "max_results": 5})
        with self.assertRaises(ValueError):
            self.registry.check_step("web.search", None)
        with self.assertRaises(ValueError):
            self.registry.check_step("web.search", {"query": "   "})
        with self.assertRaises(ValueError):
            self.registry.check_step("web.search", {"query": "x", "max_results": 50})
        with self.assertRaises(ValueError):
            self.registry.check_step("web.search", {"query": "x" * 201})

    def test_c2_source_read_checks_connector_and_action(self) -> None:
        with self.assertRaises(ValueError):
            self.registry.check_step("source.read_connector", {"connector_id": "nope", "action": "search", "query": "x"})
        with self.assertRaises(ValueError):
            self.registry.check_step("source.read_connector", {"connector_id": "disk", "action": "search", "query": "x"})
        self.assertEqual(
            self.registry.check_step("source.read_connector", {"connector_id": "disk", "action": "read", "path": "/a.txt"}),
            {"connector_id": "disk", "action": "read", "path": "/a.txt"},
        )
        with self.assertRaises(ValueError):
            self.registry.check_step("source.read_connector", {"connector_id": "disk", "action": "read"})

    def test_c2_parameters_are_refused_for_kinds_that_take_none(self) -> None:
        self.assertIsNone(self.registry.check_step("journal.write", None))
        with self.assertRaises(ValueError):
            self.registry.check_step("journal.write", {"query": "x"})


class FanOutTests(unittest.TestCase):
    def test_c3_search_fans_out_and_reports_each_connector(self) -> None:
        registry = ConnectorRegistry()
        registry.register(_ok_web("web-a"))
        registry.register(_failing_web("web-b"))
        response = registry.run_web_search("тест", 3)
        self.assertEqual(response["connectors"], {"web-a": "ok", "web-b": "connector_failed"})
        self.assertEqual(len(response["items"]), 1)
        self.assertEqual(response["items"][0]["connector_id"], "web-a")

    def test_c3_all_failing_is_one_safe_code(self) -> None:
        registry = ConnectorRegistry()
        registry.register(_failing_web("web-b"))
        with self.assertRaises(ConnectorUnavailable) as caught:
            registry.run_web_search("тест", 3)
        self.assertEqual(caught.exception.code, "web_search_failed")
        self.assertNotIn(SECRET, str(caught.exception))

    def test_c3_search_provider_is_a_web_connector(self) -> None:
        class Provider:
            provider_id = "searxng"

            def search(self, request: SearchRequest) -> SearchResponse:
                return SearchResponse(
                    provider_id="searxng",
                    results=(SearchResult(title="T", url="https://example.test", snippet="S"),),
                )

            def is_available(self) -> bool:
                return True

        registry = ConnectorRegistry()
        registry.register(search_provider_connector(Provider()))
        response = registry.run_web_search("тест", 2)
        self.assertEqual(response["connectors"], {"searxng": "ok"})
        self.assertEqual(response["items"][0]["url"], "https://example.test")


class WorkCycleConnectorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.store = SQLiteStore(self.root / "assistant.sqlite3")
        self.store.initialize()
        self.store.set_work_cycle_enabled(True)
        self.registry = ConnectorRegistry()
        self.registry.register(_ok_web("web-a"))
        self.artifacts = ArtifactStore(self.store, root=self.root / "connector-artifacts")
        self.cycle = WorkCycle(self.store, FakeModel(), connectors=self.registry, artifacts=self.artifacts)

    def _item_with_search(self, query: str = "курс доллара") -> tuple[str, str]:
        item = self.store.create_work_item("Поиск", "Найти курс", origin="aic", requested_level=2, step_budget=10)
        params = self.registry.check_step("web.search", {"query": query})
        self.store.add_work_step(item["id"], "Поиск курса", "web.search", json.dumps(params, ensure_ascii=False))
        step = self.store.next_pending_step(frozenset({"web.search"}), set())
        self.assertIsNotNone(step)
        return item["id"], step["step_id"]

    def _journal(self) -> str:
        with closing(sqlite3.connect(self.store.path)) as connection:
            return " ".join(row[0] + " " + row[1] for row in connection.execute("SELECT event_type, summary FROM journal_entries"))

    def test_c5_raw_result_is_an_owner_only_artifact_and_journal_has_no_payload(self) -> None:
        item_id, step_id = self._item_with_search()
        self.assertEqual(self.store.get_work_item(item_id)["status"], "active")
        result = self.cycle.tick(1)
        self.assertEqual(result["executed"], 1)
        outcome = self.store.get_step_result(step_id)
        self.assertEqual(outcome["status"], "ok")
        self.assertIsNotNone(outcome["artifact_id"])
        self.assertNotIn(RAW_MARKER, outcome["summary"])
        files = list(self.artifacts.root.glob("*.json"))
        self.assertEqual(len(files), 1)
        self.assertIn(RAW_MARKER, files[0].read_text(encoding="utf-8"))
        if os.name != "nt":
            self.assertEqual(files[0].stat().st_mode & 0o777, 0o600)
        self.assertNotIn(RAW_MARKER, self._journal())

    def test_c6_finished_connector_step_is_not_repeated(self) -> None:
        calls = []

        def search(params):
            calls.append(params)
            return []

        self.registry._connectors.clear()
        self.registry.register(CallableConnector("web-a", "A", "web", {"search": search}, lambda: True))
        self._item_with_search()
        self.cycle.tick(1)
        self.cycle.tick(3)
        self.assertEqual(len(calls), 1)

    def test_c4_failing_connector_schedules_retry_and_journals_only_a_code(self) -> None:
        self.registry._connectors.clear()
        self.registry.register(_failing_web("web-b"))
        _, step_id = self._item_with_search()
        result = self.cycle.tick(1)
        self.assertEqual(result["held"], 1)
        # A failed search is a source failure: scheduled for retry, not failed (owner decision 28.12.2026).
        self.assertIsNone(self.store.get_step_result(step_id))
        journal = self._journal()
        self.assertIn("web_search_failed", journal)
        self.assertIn("повтор 1 из 3", journal)
        self.assertNotIn(SECRET, journal)

    def test_c7_expired_artifacts_are_deleted_and_marked_on_tick(self) -> None:
        _, step_id = self._item_with_search()
        self.cycle.tick(1)
        artifact_files = list(self.artifacts.root.glob("*.json"))
        self.assertEqual(len(artifact_files), 1)
        future = datetime.now(timezone.utc) + timedelta(days=31)
        removed = self.artifacts.purge_expired(now=future)
        self.assertEqual(removed, 1)
        self.assertFalse(artifact_files[0].exists())
        with closing(sqlite3.connect(self.store.path)) as connection:
            deleted = connection.execute("SELECT deleted_at FROM work_artifacts").fetchone()[0]
        self.assertIsNotNone(deleted)

    def test_c8_connector_step_at_level_one_is_held_without_calling_connector(self) -> None:
        calls = []
        self.registry._connectors.clear()
        self.registry.register(CallableConnector("web-a", "A", "web", {"search": lambda p: calls.append(p) or []}, lambda: True))
        item = self.store.create_work_item("Поиск", "Найти", origin="user", requested_level=1, step_budget=5)
        params = self.registry.check_step("web.search", {"query": "x"})
        self.store.add_work_step(item["id"], "Поиск", "web.search", json.dumps(params))
        self.cycle.tick(2)
        self.assertEqual(calls, [])

    def test_c9_oversized_result_is_refused(self) -> None:
        big = "x" * (MAX_ARTIFACT_BYTES + 10)
        self.registry._connectors.clear()
        self.registry.register(CallableConnector("web-a", "A", "web", {"search": lambda p: [{"t": big}]}, lambda: True))
        _, step_id = self._item_with_search()
        self.cycle.tick(1)
        self.assertEqual(self.store.get_step_result(step_id)["status"], "failed")
        self.assertEqual(list(self.artifacts.root.glob("*.json")), [])


class ConnectorApiTests(unittest.TestCase):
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
        self.app = create_app(self.settings, self.store, FakeModel())

    def _run(self, scenario) -> None:
        async def runner() -> None:
            async with self.app.router.lifespan_context(self.app):
                transport = httpx.ASGITransport(app=self.app)
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
                    await scenario(client)

        asyncio.run(runner())

    def test_c11_api_validates_step_parameters_and_lists_connectors(self) -> None:
        async def scenario(client) -> None:
            connectors = (await client.get("/v1/connectors")).json()["connectors"]
            self.assertEqual(
                {c["connector_id"] for c in connectors}, {"yandex-mail", "yandex-disk", "mailru", "mailru-send", "cbr-rates", "local-chat"}
            )
            for row in connectors:
                self.assertNotIn("host", str(row).lower())
                self.assertLessEqual(set(row["actions"]), {"search", "list", "read", "rate", "send"})

            item = (
                await client.post(
                    "/v1/work-items",
                    json={"origin": "user", "title": "Поиск", "goal": "Найти", "requested_level": 1, "step_budget": 5},
                )
            ).json()
            url = f"/v1/work-items/{item['id']}/steps"
            missing = await client.post(url, json={"title": "Поиск", "action_kind": "web.search"})
            self.assertEqual(missing.status_code, 422)
            unknown = await client.post(
                url,
                json={"title": "Чтение", "action_kind": "source.read_connector",
                      "params": {"connector_id": "nope", "action": "search", "query": "x"}},
            )
            self.assertEqual(unknown.status_code, 422)
            write_like = await client.post(
                url,
                json={"title": "Отправка", "action_kind": "source.read_connector",
                      "params": {"connector_id": "mailru", "action": "send", "query": "x"}},
            )
            self.assertEqual(write_like.status_code, 422)
            ok = await client.post(
                url,
                json={"title": "Поиск курса", "action_kind": "source.read_connector",
                      "params": {"connector_id": "mailru", "action": "search", "query": "счёт"}},
            )
            self.assertEqual(ok.status_code, 201)
            self.assertEqual(ok.json()["steps"][-1]["action_kind"], "source.read_connector")

        self._run(scenario)


if __name__ == "__main__":
    unittest.main()
