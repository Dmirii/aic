"""Template «build_site» (owner decision 28.12.2026): skill + draft + file step write a small site into the task folder.

The draft step may name a skill (an instruction for the draft, never a permission) and a file
(the draft becomes that file's text). Code fences around a file are removed.
"""

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from app.artifacts import ArtifactStore
from app.connectors import ConnectorRegistry
from app.database import SQLiteStore
from app.skills import SkillStore
from app.task_templates import DEFAULT_TEMPLATES_DIR, load_templates
from app.work_cycle import WorkCycle, _strip_code_fence

SKILL_BODY = "ПРАВИЛО-СКИЛЛА: только статические файлы."


class ScriptedModel:
    def __init__(self, *answers: str) -> None:
        self.answers = list(answers)
        self.calls: list[list[dict[str, str]]] = []

    def chat(self, messages: list[dict[str, str]]) -> str:
        self.calls.append(messages)
        return self.answers.pop(0)


class SiteTemplateTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = SQLiteStore(self.root / "assistant.sqlite3")
        self.store.initialize()
        self.store.set_work_cycle_enabled(True)
        self.skills = SkillStore(self.root / "skills")
        self.skills.save("web-developer", "Сайт из статических файлов.", SKILL_BODY)

    def _template_steps(self) -> list[dict]:
        template = load_templates(DEFAULT_TEMPLATES_DIR)["build_site"]
        return [{"title": s.title, "kind": s.action_kind, "params": s.params or {}} for s in template.steps]

    def _item(self) -> str:
        item = self.store.create_work_item("Сайт кофейни", "сделай сайт про кофейню", origin="global", requested_level=2, step_budget=10)
        for step in self._template_steps():
            self.store.add_work_step(item["id"], step["title"], step["kind"], json.dumps(step["params"], ensure_ascii=False))
        self.store.request_work_item_scope(item["id"])
        approval = self.store.get_work_item(item["id"])["pending_approvals"][0]
        self.store.decide_owner_approval(approval["id"], True)
        return item["id"]

    def _cycle(self, model: ScriptedModel, skill_store: SkillStore | None) -> WorkCycle:
        return WorkCycle(
            self.store,
            model,
            artifacts=ArtifactStore(self.store, root=self.root / "artifacts"),
            clock=lambda: datetime(2026, 12, 28, 9, 0).astimezone(),
            task_files_root=self.root / "aic-files",
            skill_store=skill_store,
        )

    def test_template_loads_and_every_step_is_valid(self) -> None:
        registry = ConnectorRegistry()
        for step in self._template_steps():
            with self.subTest(step=step["title"]):
                self.assertIsNotNone(registry.check_step(step["kind"], dict(step["params"])))

    def test_site_is_written_with_skill_and_code_fences_removed(self) -> None:
        item_id = self._item()
        model = ScriptedModel(
            "```html\n<h1>Кофейня</h1>\n```",
            "body { color: #333; }",
        )
        self._cycle(model, self.skills).tick(4)
        folder = self.root / "aic-files" / "tasks" / item_id
        self.assertEqual((folder / "index.html").read_text(encoding="utf-8"), "<h1>Кофейня</h1>\n")
        self.assertEqual((folder / "style.css").read_text(encoding="utf-8"), "body { color: #333; }")
        self.assertEqual([s["status"] for s in self.store.get_work_item(item_id)["steps"]], ["done"] * 4)
        self.assertIn(SKILL_BODY, model.calls[0][0]["content"])
        self.assertIn(SKILL_BODY, model.calls[1][0]["content"])

    def test_missing_skill_stops_the_draft_with_a_code(self) -> None:
        item_id = self._item()
        model = ScriptedModel("не должно использоваться")
        self._cycle(model, None).tick(1)
        self.assertEqual(model.calls, [])
        self.assertEqual(self.store.get_work_item(item_id)["steps"][0]["status"], "failed")
        journal = " ".join(e["summary"] for e in self.store.list_journal(limit=20))
        self.assertIn("skill_missing", journal)

    def test_fence_removal_keeps_plain_text(self) -> None:
        self.assertEqual(_strip_code_fence("```css\na{}\n```"), "a{}\n")
        self.assertEqual(_strip_code_fence("a{}"), "a{}")


if __name__ == "__main__":
    unittest.main()


class SitePlannerTests(unittest.TestCase):
    def test_planner_accepts_the_site_template_when_the_model_picks_it(self) -> None:
        from app.goal_planner import plan_goal
        from tests.template_fixtures import PlanningModel

        choice = {"template": "build_site", "time": None, "weekdays": None, "topic": "кофейня", "source": None}
        plan = plan_goal("сделай сайт про кофейню", load_templates(DEFAULT_TEMPLATES_DIR), PlanningModel(choice), ConnectorRegistry())
        self.assertIsNotNone(plan)
        self.assertEqual(plan.template.template_id, "build_site")
        self.assertEqual(len(plan.template.steps), 4)
