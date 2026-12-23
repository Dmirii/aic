# Copyright 2026 Dmitrii. Licensed under the Apache License, Version 2.0.
"""Permanent deletion of tasks: subtasks, results and stored files go together; running tasks are refused."""

import tempfile
import unittest
from pathlib import Path

from app.artifacts import ArtifactStore
from app.database import SQLiteStore


class WorkItemDeleteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = SQLiteStore(Path(self.tmp.name) / "assistant.sqlite3")
        self.store.initialize()
        self.artifacts = ArtifactStore(self.store, Path(self.tmp.name) / "connector-artifacts")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _item(self, title: str) -> dict:
        return self.store.create_work_item(title, "Цель", origin="user", requested_level=1, step_budget=10)

    def test_d_del1_deletes_task_with_steps(self) -> None:
        item = self._item("Черновик")
        self.store.add_work_step(item["id"], "Шаг", "draft.write_internal")
        self.store.set_work_item_status(item["id"], "pause")
        self.assertEqual(self.store.delete_work_item(item["id"]), [])
        self.assertIsNone(self.store.get_work_item(item["id"]))
        self.assertIsNone(self.store.delete_work_item(item["id"]))

    def test_d_del2_refuses_running_task(self) -> None:
        item = self._item("Работает")
        with self.store._connection() as connection:
            connection.execute("UPDATE work_items SET status = 'active' WHERE id = ?", (item["id"],))
        with self.assertRaises(ValueError):
            self.store.delete_work_item(item["id"])
        self.assertIsNotNone(self.store.get_work_item(item["id"]))
        self.store.set_work_item_status(item["id"], "pause")
        self.assertEqual(self.store.delete_work_item(item["id"]), [])
        self.assertIsNone(self.store.get_work_item(item["id"]))

    def test_d_del3_active_subtask_blocks_parent(self) -> None:
        parent = self._item("Родитель")
        child = self.store.create_work_item(
            "Подзадача", "Цель", origin="user", requested_level=1, step_budget=5, parent_id=parent["id"]
        )
        with self.store._connection() as connection:
            connection.execute("UPDATE work_items SET status = 'active' WHERE id = ?", (child["id"],))
        with self.assertRaises(ValueError):
            self.store.delete_work_item(parent["id"])
        self.assertIsNotNone(self.store.get_work_item(child["id"]))

    def test_d_del4_removes_children_results_and_files(self) -> None:
        parent = self._item("Родитель")
        child = self.store.create_work_item(
            "Подзадача", "Цель", origin="user", requested_level=1, step_budget=5, parent_id=parent["id"]
        )
        step_id = self.store.add_work_step(child["id"], "Шаг", "draft.write_internal")["steps"][-1]["id"]
        self.store.set_work_item_status(child["id"], "pause")
        self.store.set_work_item_status(parent["id"], "pause")
        artifact_id = self.artifacts.save(step_id, "web", "search", {"query": "x"})
        with self.store._connection() as connection:
            file_name = connection.execute(
                "SELECT file_name FROM work_artifacts WHERE id = ?", (artifact_id,)
            ).fetchone()[0]
        self.assertTrue((self.artifacts.root / file_name).exists())
        files = self.store.delete_work_item(parent["id"])
        self.assertEqual(files, [file_name])
        self.artifacts.remove_files(files)
        self.assertFalse((self.artifacts.root / file_name).exists())
        self.assertIsNone(self.store.get_work_item(child["id"]))


if __name__ == "__main__":
    unittest.main()
