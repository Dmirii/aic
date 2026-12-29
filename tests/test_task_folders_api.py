"""`GET /v1/task-folders`: task folders in the AIC folder; title and id in the list, disk path only as a detail."""

import asyncio
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

import httpx

from app.api import create_app
from app.database import SQLiteStore
from app.settings import Settings
from app.task_files import write_task_file


class _NoModel:
    def chat(self, messages):
        return "ok"

    def model_available(self) -> bool:
        return True

    def close(self) -> None:
        pass


class TaskFoldersApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.files_root = root / "data" / "aic-files"
        self.settings = replace(
            Settings.from_env(), database_path=root / "assistant.sqlite3", local_files_root=self.files_root
        )
        self.store = SQLiteStore(self.settings.database_path)
        self.store.initialize()
        self.app = create_app(self.settings, self.store, _NoModel())

    def _get(self) -> dict:
        async def runner() -> dict:
            async with self.app.router.lifespan_context(self.app):
                transport = httpx.ASGITransport(app=self.app)
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
                    response = await client.get("/v1/task-folders")
                    self.assertEqual(response.status_code, 200)
                    return response.json()

        return asyncio.run(runner())

    def test_empty_when_no_task_has_files(self) -> None:
        self.store.create_work_item("Сайт", "цель", origin="global", requested_level=2, step_budget=3)
        self.assertEqual(self._get(), {"folders": []})

    def test_lists_title_id_and_files_with_the_path_only_as_detail(self) -> None:
        item = self.store.create_work_item("Сайт кофейни", "цель", origin="global", requested_level=2, step_budget=3)
        write_task_file(self.files_root, item["id"], "index.html", "<p>x</p>")
        write_task_file(self.files_root, item["id"], "style.css", "a{}")
        folder = self._get()["folders"]
        self.assertEqual(len(folder), 1)
        entry = folder[0]
        self.assertEqual(entry["title"], "Сайт кофейни")
        self.assertEqual(entry["short_id"], item["id"][:8])
        self.assertEqual(entry["files"], ["index.html", "style.css"])
        self.assertEqual(entry["path"], f"data/aic-files/tasks/{item['id']}")

    def test_folders_of_unknown_or_unsafe_names_are_not_listed(self) -> None:
        (self.files_root / "tasks" / "not-a-task-id").mkdir(parents=True)
        (self.files_root / "tasks" / "not-a-task-id" / "x.txt").write_text("x", encoding="utf-8")
        self.assertEqual(self._get(), {"folders": []})


if __name__ == "__main__":
    unittest.main()
