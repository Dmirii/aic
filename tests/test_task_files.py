"""Step «записать файл задачи» (owner decision 28.12.2026): text files only, only inside the task's own folder."""

import json
import os
import tempfile
import unittest
from pathlib import Path

from app.artifacts import ArtifactStore
from app.connectors import ConnectorRegistry
from app.database import SQLiteStore
from app.task_files import MAX_TASK_FILE_BYTES, TaskFileError, task_folder, write_task_file
from app.task_policy import EXECUTABLE_KINDS, Decision, decide
from app.work_cycle import WorkCycle

ITEM_ID = "3f2a9c1e-7b4d-4e8a-9c2b-1a2b3c4d5e6f"


class FileNameTests(unittest.TestCase):
    def test_plain_text_names_are_accepted(self) -> None:
        for name in ("index.html", "style.css", "notes_1.md", "data.json", "a.txt"):
            with self.subTest(name=name):
                self.assertEqual(write_check(name), name)

    def test_paths_extensions_and_odd_names_are_refused(self) -> None:
        for name in ("../x.html", "a/b.html", "a\\b.html", "index.exe", "index.html.exe", ".hidden", "Файл.txt", "x" * 70 + ".txt", "", None):
            with self.subTest(name=name), self.assertRaises(TaskFileError):
                write_check(name)


def write_check(name):
    from app.task_files import check_file_name

    return check_file_name(name)


class WriteTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "aic-files"

    def test_file_lands_in_the_task_folder(self) -> None:
        path = write_task_file(self.root, ITEM_ID, "index.html", "<h1>Кофе</h1>\n")
        self.assertEqual(path, self.root / "tasks" / ITEM_ID / "index.html")
        self.assertEqual(path.read_text(encoding="utf-8"), "<h1>Кофе</h1>\n")
        self.assertEqual(sorted(p.name for p in path.parent.iterdir()), ["index.html"])  # no temp file left

    def test_existing_file_in_the_same_task_folder_is_replaced(self) -> None:
        write_task_file(self.root, ITEM_ID, "index.html", "первая")
        path = write_task_file(self.root, ITEM_ID, "index.html", "вторая")
        self.assertEqual(path.read_text(encoding="utf-8"), "вторая")

    def test_task_id_cannot_point_outside_the_folder(self) -> None:
        for bad in ("../../etc", "..", "../tasks", "", "xyz", "3f2a9c1e/../../x"):
            with self.subTest(bad=bad), self.assertRaises(TaskFileError):
                task_folder(self.root, bad)

    def test_content_must_be_text_and_small(self) -> None:
        with self.assertRaises(TaskFileError):
            write_task_file(self.root, ITEM_ID, "a.txt", "с\x00нулём")
        with self.assertRaises(TaskFileError):
            write_task_file(self.root, ITEM_ID, "a.txt", "я" * (MAX_TASK_FILE_BYTES // 2 + 10))
        self.assertFalse((self.root / "tasks" / ITEM_ID / "a.txt").exists())

    @unittest.skipIf(os.name == "nt", "symbolic links need extra rights on Windows")
    def test_symbolic_link_on_the_way_is_refused(self) -> None:
        outside = Path(self.root.parent) / "outside"
        outside.mkdir(parents=True)
        self.root.mkdir(parents=True)
        (self.root / "tasks").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(TaskFileError):
            write_task_file(self.root, ITEM_ID, "a.txt", "текст")
        self.assertEqual(list(outside.iterdir()), [])


class StepTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = SQLiteStore(self.root / "assistant.sqlite3")
        self.store.initialize()
        self.store.set_work_cycle_enabled(True)

    def _item_with_file_step(self, file_name: str = "index.html", content: str = "<p>ok</p>") -> str:
        item = self.store.create_work_item("Сайт", "сделать сайт", origin="global", requested_level=2, step_budget=5)
        self.store.add_work_step(
            item["id"], "Записать главную", "file.write_task",
            json.dumps({"file_name": file_name, "content": content}),
        )
        self.store.request_work_item_scope(item["id"])
        approval = self.store.get_work_item(item["id"])["pending_approvals"][0]
        self.store.decide_owner_approval(approval["id"], True)
        return item["id"]

    def _cycle(self, files_root: Path | None) -> WorkCycle:
        from datetime import datetime

        return WorkCycle(
            self.store,
            None,
            artifacts=ArtifactStore(self.store, root=self.root / "artifacts"),
            clock=lambda: datetime(2026, 12, 28, 9, 0).astimezone(),
            task_files_root=files_root,
        )

    def test_step_writes_the_file_and_reports_its_place(self) -> None:
        item_id = self._item_with_file_step()
        files = self.root / "aic-files"
        self._cycle(files).tick(1)
        step = self.store.get_work_item(item_id)["steps"][0]
        self.assertEqual(step["status"], "done")
        self.assertEqual((files / "tasks" / item_id / "index.html").read_text(encoding="utf-8"), "<p>ok</p>")
        self.assertEqual(step["result_text"], f"Записан файл: tasks/{item_id}/index.html")

    def test_without_a_folder_the_step_fails_with_a_code_only(self) -> None:
        item_id = self._item_with_file_step()
        self._cycle(None).tick(1)
        self.assertEqual(self.store.get_work_item(item_id)["steps"][0]["status"], "failed")
        journal = " ".join(e["summary"] for e in self.store.list_journal(limit=20))
        self.assertIn("files_unavailable", journal)

    def test_refused_file_name_is_not_written_and_is_not_planned(self) -> None:
        registry = ConnectorRegistry()
        for bad in ({"file_name": "../x.html", "content": "t"}, {"file_name": "index.exe", "content": "t"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                registry.check_step("file.write_task", bad)
        canonical = registry.check_step("file.write_task", {"file_name": "index.html", "content": "t"})
        self.assertEqual(canonical, {"file_name": "index.html", "content": "t"})


class PolicyTests(unittest.TestCase):
    def test_kind_is_executable_and_needs_the_task_scope(self) -> None:
        self.assertIn("file.write_task", EXECUTABLE_KINDS)
        self.assertEqual(decide("file.write_task", approved_level=1), Decision.DENY)
        self.assertEqual(decide("file.write_task", approved_level=2), Decision.ALLOW)
        self.assertEqual(decide("file.write_task", approved_level=0), Decision.OWNER_APPROVAL)


if __name__ == "__main__":
    unittest.main()
