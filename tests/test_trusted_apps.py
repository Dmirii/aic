"""Command-line access for trusted programs (roadmap item 18)."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

from app.artifacts import ArtifactStore
from app.connectors import ConnectorRegistry
from app.database import SQLiteStore
from app.tool_call import ToolCallError
from app.tool_registry import propose_step
from app.task_policy import Decision, decide
from app.trusted_apps import AppError, check_args, parse_trusted_apps, run_trusted
from app.work_cycle import WorkCycle


class ParseTests(unittest.TestCase):
    def test_entries_are_id_and_absolute_path(self) -> None:
        apps = parse_trusted_apps("blender=C:\\Program Files\\Blender\\blender.exe; tool2=/usr/bin/tool2")
        self.assertEqual(apps, {"blender": "C:\\Program Files\\Blender\\blender.exe", "tool2": "/usr/bin/tool2"})
        self.assertEqual(parse_trusted_apps(None), {})

    def test_bad_entries_are_refused(self) -> None:
        for bad in ("Blender=/x", "tool", "tool=relative/path", "bad id=/x"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_trusted_apps(bad)


class ArgumentTests(unittest.TestCase):
    def test_plain_tokens_pass(self) -> None:
        self.assertEqual(check_args("--background scene.blend --python render.py"), ["--background", "scene.blend", "--python", "render.py"])

    def test_paths_quotes_and_shell_characters_are_refused(self) -> None:
        for bad in ("../secret.txt", "/etc/passwd", "C:\\Windows\\x", "a;rm", "'quoted'", "x|y", "$HOME"):
            with self.subTest(bad=bad), self.assertRaises(AppError) as caught:
                check_args(bad)
            self.assertEqual(caught.exception.code, "bad_arg")

    def test_too_many_arguments_are_refused(self) -> None:
        with self.assertRaises(AppError) as caught:
            check_args(["a"] * 21)
        self.assertEqual(caught.exception.code, "too_many_args")


class ProposalAndRunTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = SQLiteStore(self.root / "assistant.sqlite3")
        self.store.initialize()
        self.connectors = ConnectorRegistry()
        self.connectors.trusted_apps = {"py": sys.executable}
        self.item = self.store.create_work_item("Программа", "Запустить программу", origin="user", requested_level=2, step_budget=5)

    def test_model_proposal_becomes_a_step_with_the_command_line_in_its_title(self) -> None:
        step = propose_step(self.store, self.connectors, self.item["id"], '{"tool": "app.run", "arguments": {"app": "py", "args": "--version"}}')
        self.assertEqual(step["action_kind"], "app.run")
        self.assertEqual(step["status"], "pending")
        self.assertEqual(step["title"], "Запуск программы: py --version")

    def test_unknown_program_is_refused(self) -> None:
        with self.assertRaises(ToolCallError):
            propose_step(self.store, self.connectors, self.item["id"], '{"tool": "app.run", "arguments": {"app": "rm", "args": "-rf x"}}')
        self.assertEqual(self.store.get_work_item(self.item["id"])["steps"], [])

    def test_run_uses_the_task_folder_and_keeps_only_the_exit_code_and_output(self) -> None:
        cycle = WorkCycle(self.store, None, connectors=self.connectors,
                          artifacts=ArtifactStore(self.store, root=self.root / "artifacts"), task_files_root=self.root)
        candidate = {"work_item_id": self.item["id"]}
        text = cycle._run_app(candidate, {"app": "py", "args": ["--version"]})
        self.assertIn("завершилась с кодом 0", text)
        self.assertIn("Python", text)

    def test_timeout_is_a_fixed_code(self) -> None:
        with self.assertRaises(AppError) as caught:
            run_trusted(sys.executable, ["-c", "import time; time.sleep(5)"], self.root, timeout=0.5)
        self.assertEqual(caught.exception.code, "app_timeout")

    def test_a_run_waits_for_the_owner_then_runs_once(self) -> None:
        propose_step(self.store, self.connectors, self.item["id"], '{"tool": "app.run", "arguments": {"app": "py", "args": "--version"}}')
        self.store.set_work_cycle_enabled(True)
        cycle = WorkCycle(self.store, None, connectors=self.connectors,
                          artifacts=ArtifactStore(self.store, root=self.root / "artifacts"), task_files_root=self.root)
        cycle.tick(3)
        item = self.store.get_work_item(self.item["id"])
        self.assertEqual(item["steps"][-1]["status"], "awaiting_approval")
        self.assertEqual(item["steps"][-1]["title"], "Запуск программы: py --version")  # the owner sees the command line
        approval = item["pending_approvals"][0]
        self.store.decide_owner_approval(approval["id"], True)
        cycle.tick(3)
        step = self.store.get_work_item(self.item["id"])["steps"][-1]
        self.assertEqual(step["status"], "done")
        self.assertIn("Python", step["result_text"])

    def test_app_run_needs_the_owner_approval_before_it_runs(self) -> None:
        self.assertNotEqual(decide("app.run", approved_level=2, action_approved=False), Decision.ALLOW)
        self.assertEqual(decide("app.run", approved_level=2, action_approved=True), Decision.ALLOW)


if __name__ == "__main__":
    unittest.main()
