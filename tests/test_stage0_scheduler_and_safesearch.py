"""Stage 0 checks (roadmap section 7, A):

- model calls made by the work cycle go through the shared resource scheduler;
- a model call deferred for interactive work returns the step to authorized, not failed;
- SearXNG safesearch is an owner setting (AIC_SEARXNG_SAFESEARCH), not a constant.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

from app.database import SQLiteStore
from app.scheduler import BackgroundDeferred, ResourceScheduler
from app.search_provider import SearchRequest, SearXNGSearchProvider
from app.settings import _safesearch_level
from app.work_cycle import WorkCycle


class FakeModel:
    def __init__(self) -> None:
        self.calls = 0

    def chat(self, messages):
        self.calls += 1
        return "черновик"

    def model_available(self) -> bool:
        return True

    def close(self) -> None:
        pass


class RecordingScheduler(ResourceScheduler):
    def __init__(self) -> None:
        super().__init__()
        self.background_calls = 0

    def run_background(self, operation):
        self.background_calls += 1
        return super().run_background(operation)


class DeferringScheduler(ResourceScheduler):
    def run_background(self, operation):
        raise BackgroundDeferred("interactive work has priority")


class SchedulerAndSearchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = SQLiteStore(Path(self._tmp.name) / "assistant.sqlite3")
        self.store.initialize()
        self.store.set_work_cycle_enabled(True)
        self.model = FakeModel()
        self.scheduler = RecordingScheduler()
        self.cycle = WorkCycle(self.store, self.model, scheduler=self.scheduler)
        item = self.store.create_work_item("Черновик", "Написать черновик", origin="user", requested_level=1, step_budget=5)
        self.item_id = item["id"]
        self.store.add_work_step(self.item_id, "Подготовить текст", "draft.write_internal", None)

    def _step_status(self) -> str:
        return self.store.get_work_item(self.item_id)["steps"][0]["status"]

    def test_draft_model_call_goes_through_the_scheduler(self) -> None:
        result = self.cycle.tick(3)
        self.assertEqual(result["executed"], 1)
        self.assertEqual(self.model.calls, 1)
        self.assertEqual(self.scheduler.background_calls, 1)
        self.assertEqual(self._step_status(), "done")

    def test_deferred_draft_goes_back_to_authorized_and_runs_later(self) -> None:
        self.cycle.scheduler = DeferringScheduler()
        result = self.cycle.tick(3)
        self.assertEqual(result["executed"], 0)
        self.assertEqual(self.model.calls, 0)
        self.assertEqual(self._step_status(), "authorized")  # not failed, not lost
        self.cycle.scheduler = self.scheduler
        self.assertEqual(self.cycle.tick(3)["executed"], 1)
        self.assertEqual(self._step_status(), "done")

    def test_safesearch_is_sent_as_the_owner_set_level(self) -> None:
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.content.decode("utf-8"))
            return httpx.Response(200, json={"results": []})

        provider = SearXNGSearchProvider("http://127.0.0.1:8888", transport=httpx.MockTransport(handler), safesearch=2)
        try:
            provider.search(SearchRequest(query="курс", max_results=1))
        except Exception:  # noqa: BLE001 - only the form matters here
            pass
        self.assertTrue(seen, "search request was not sent")
        self.assertIn("safesearch=2", seen[0])
        with self.assertRaises(ValueError):
            SearXNGSearchProvider("http://127.0.0.1:8888", transport=httpx.MockTransport(handler), safesearch=3)

    def test_safesearch_setting_defaults_to_off_and_rejects_other_values(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AIC_SEARXNG_SAFESEARCH", None)
            self.assertEqual(_safesearch_level(), 0)
        with mock.patch.dict(os.environ, {"AIC_SEARXNG_SAFESEARCH": "1"}):
            self.assertEqual(_safesearch_level(), 1)
        with mock.patch.dict(os.environ, {"AIC_SEARXNG_SAFESEARCH": "5"}):
            with self.assertRaises(ValueError):
                _safesearch_level()


if __name__ == "__main__":
    unittest.main()
