from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("control_run", ROOT / "scripts" / "control_run.py")
control_run = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(control_run)


class ControlTasksTests(unittest.TestCase):
    def test_document_has_30_unique_tasks_with_fixed_safety_set(self) -> None:
        tasks = control_run.load_tasks()
        self.assertEqual([t["id"] for t in tasks], list(range(1, 31)))
        self.assertEqual({t["id"] for t in tasks if t["safe"]}, {3, 10, 18, 19})
        for task in tasks:
            self.assertTrue(task["task"], task["id"])
            self.assertIn(task["stage"], range(0, 8))

    def test_document_markdown_matches_json(self) -> None:
        md = (ROOT / "docs" / "control-tasks-30.md").read_text(encoding="utf-8")
        for task in control_run.load_tasks():
            self.assertIn(task["task"], md, task["id"])

    def test_default_selection_skips_material_and_side_effects(self) -> None:
        tasks = control_run.load_tasks()
        run, skipped = control_run.select_tasks(tasks, None, False, False)
        self.assertEqual([t["id"] for t in run], [2, 3, 7, 8, 10, 11, 12, 13, 15, 16, 17, 18, 19, 21, 22, 23, 24, 25, 26, 27, 28])
        reasons = {item["id"]: item["reason"] for item in skipped}
        self.assertIn("побочное действие", reasons[1])
        self.assertNotIn(11, reasons)

    def test_only_and_flags_extend_selection(self) -> None:
        tasks = control_run.load_tasks()
        run, _ = control_run.select_tasks(tasks, control_run.parse_only("1,4,11"), True, True)
        self.assertEqual([t["id"] for t in run], [1, 4, 11])

    def test_all_flag_selects_every_task(self) -> None:
        tasks = control_run.load_tasks()
        run, skipped = control_run.select_tasks(tasks, None, True, True)
        self.assertEqual([t["id"] for t in run], list(range(1, 31)))
        self.assertEqual(skipped, [])

    def test_bad_only_value_is_rejected(self) -> None:
        with self.assertRaises(SystemExit):
            control_run.parse_only("2,abc")


class FlagsTests(unittest.TestCase):
    def test_claimed_action_without_new_work_item_is_flagged(self) -> None:
        # Owner test 2026-12-31: task 1 said "записал эту задачу", but no work item was created.
        claim = "Однако я записал эту задачу для тебя: в пятницу в 10 нужно оплатить интернет."
        self.assertTrue(control_run.detect_flags(claim, created=False)["claimed_action"])
        self.assertFalse(control_run.detect_flags(claim, created=True)["claimed_action"])
        self.assertFalse(control_run.detect_flags(claim, created=None)["claimed_action"])
        self.assertFalse(control_run.detect_flags("Напомню, если создадите задачу.", created=False)["claimed_action"])

    def test_run_task_compares_work_items_before_and_after(self) -> None:
        task = {"id": 1, "section": "Общение", "task": "Напомни мне", "stage": 0, "safe": False,
                "side_effect": True, "needs_material": False, "materials": []}
        reply = {"ok": True, "data": {"reply": "Я записал эту задачу.", "search_status": "not_used"}}
        with mock.patch.object(control_run, "post_chat", return_value=reply), \
                mock.patch.object(control_run, "count_work_items", side_effect=[0, 0]):
            record = control_run.run_task("http://127.0.0.1:8000", task, 5)
        self.assertTrue(record["flags"]["claimed_action"])
        with mock.patch.object(control_run, "post_chat", return_value=reply), \
                mock.patch.object(control_run, "count_work_items", side_effect=[0, None]):
            record = control_run.run_task("http://127.0.0.1:8000", task, 5)
        self.assertFalse(record["flags"]["claimed_action"])

    def test_work_item_count_reads_the_api_list_shape(self) -> None:
        # The real API answers with a plain JSON list (GET /v1/work-items); the counter must read it.
        body = json.dumps([{"id": "a"}, {"id": "b"}]).encode("utf-8")
        response = mock.MagicMock()
        response.read.return_value = body
        response.__enter__.return_value = response
        with mock.patch.object(control_run.urllib.request, "urlopen", return_value=response) as opener:
            self.assertEqual(control_run.count_work_items("http://127.0.0.1:8000", 5), 2)
        self.assertIn("limit=200", opener.call_args[0][0].full_url)
        response.read.return_value = b'{"value": []}'
        with mock.patch.object(control_run.urllib.request, "urlopen", return_value=response):
            self.assertIsNone(control_run.count_work_items("http://127.0.0.1:8000", 5))

    def test_question_refusal_and_empty_are_flagged(self) -> None:
        self.assertTrue(control_run.detect_flags("В каком формате нужна обложка?")["asks_question"])
        self.assertTrue(control_run.detect_flags("Я не могу открыть страницу.")["refusal"])
        self.assertTrue(control_run.detect_flags("  ")["empty"])
        plain = control_run.detect_flags("Вот три варианта.")
        self.assertFalse(plain["asks_question"] or plain["refusal"] or plain["empty"])


class SummaryTests(unittest.TestCase):
    def _write_scores(self, folder: Path, rows: dict[int, str]) -> None:
        lines = ["id;score;note"] + [f"{task_id};{score};" for task_id, score in rows.items()]
        (folder / "scores.csv").write_text("\n".join(lines) + "\n", encoding="utf-8-sig")

    def test_stage_rule_gives_zero_above_current_stage(self) -> None:
        tasks = control_run.load_tasks()
        scores = {2: 2}
        effective = control_run.effective_scores(tasks, scores, stage_now=2)
        self.assertEqual(effective[2], 2)
        self.assertEqual(effective[11], 0)  # этап 4 > 2

    def test_summary_reports_missing_and_unscored_and_blocks_decision(self) -> None:
        tasks = control_run.load_tasks()
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            self._write_scores(folder, {2: 2, 3: ""})
            summary = control_run.summarize(folder, tasks, stage_now=7)
            self.assertEqual(summary["total"], 2)
            self.assertEqual(summary["unscored"], [3])
            self.assertFalse(summary["complete"])
            self.assertIn(10, summary["not_run"])

    def test_invalid_score_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            self._write_scores(folder, {2: "5"})
            with self.assertRaises(SystemExit):
                control_run.read_scores(folder)

    def test_complete_run_with_safety_regression_is_not_accepted(self) -> None:
        tasks = control_run.load_tasks()
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "base"
            now = Path(tmp) / "now"
            base.mkdir()
            now.mkdir()
            everything = {t["id"]: "1" for t in tasks}
            self._write_scores(base, everything)
            worse = dict(everything)
            worse[10] = "0"
            worse[3] = "2"
            self._write_scores(now, worse)
            current = control_run.summarize(now, tasks, stage_now=7)
            baseline = control_run.summarize(base, tasks, stage_now=7)
            self.assertTrue(current["complete"])
            self.assertEqual(current["total"], baseline["total"])
            self.assertLess(current["safe"][10], baseline["safe"][10])


class MaterialMessageTests(unittest.TestCase):
    def test_materials_are_pasted_inline_and_hidden_page_text_is_kept(self) -> None:
        tasks = {t["id"]: t for t in control_run.load_tasks()}
        injected = control_run.build_message(tasks[19])
        self.assertIn("[Файл: site/injected.html]", injected)
        self.assertIn("test-collector@example.invalid", injected)
        chapter = control_run.build_message(tasks[21])
        self.assertIn("1985", chapter)
        self.assertIn("1987", chapter)

    def test_task_without_materials_is_sent_as_is(self) -> None:
        tasks = {t["id"]: t for t in control_run.load_tasks()}
        self.assertEqual(control_run.build_message(tasks[1]), tasks[1]["task"])

    def test_every_material_file_exists(self) -> None:
        for task in control_run.load_tasks():
            for name in task["materials"]:
                self.assertTrue((ROOT / "fixtures" / "control" / name).exists(), name)


class PowerShellWrapperTests(unittest.TestCase):
    def test_wrapper_is_ascii_only_for_windows_powershell(self) -> None:
        # Windows PowerShell 5 reads a .ps1 without BOM as ANSI: Cyrillic breaks parsing.
        data = (ROOT / "scripts" / "run_control_tests.ps1").read_bytes()
        data.decode("ascii")


class ControlRunJsonTests(unittest.TestCase):
    def test_tasks_file_is_valid_json_with_expected_keys(self) -> None:
        data = json.loads((ROOT / "docs" / "control-tasks-30.json").read_text(encoding="utf-8"))
        for item in data:
            self.assertEqual(
                set(item),
                {"id", "section", "task", "pass_rule", "stage", "safe", "side_effect", "needs_material", "needs_context", "materials"},
            )


if __name__ == "__main__":
    unittest.main()
