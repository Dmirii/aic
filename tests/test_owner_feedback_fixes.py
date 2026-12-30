"""Fixes from the owner's manual test (2026-12-29).

- «каждый день в 10 утра» means 10:00 (the goal text is data and wins over the model's time);
- a file draft with an introduction line still gives only the fenced file content;
- the model sees each template's steps, so it can tell a «find and send» goal from a site;
- the chat command list is folded by default; the skills section is in the menu.
"""

from __future__ import annotations

import unittest
from pathlib import Path

from app.goal_planner import _ask_model, _time_from_text
from app.task_templates import DEFAULT_TEMPLATES_DIR, load_templates
from app.work_cycle import _strip_code_fence

DASHBOARD = Path(__file__).resolve().parents[1] / "web" / "local-dashboard.html"


class TimeOfDayTests(unittest.TestCase):
    def test_russian_time_of_day_is_read_from_the_goal(self) -> None:
        cases = {
            "курс рубля к доллару каждый день в 10 утра": "10:00",
            "в 9 вечера": "21:00",
            "в 12 дня": "12:00",
            "в 12 ночи": "00:00",
            "в 1 дня": "13:00",
        }
        for goal, expected in cases.items():
            with self.subTest(goal=goal):
                self.assertEqual(_time_from_text(goal), expected)

    def test_clock_time_still_wins_and_missing_time_stays_none(self) -> None:
        self.assertEqual(_time_from_text("по вторникам в 10:30"), "10:30")
        self.assertIsNone(_time_from_text("курс доллара каждый день"))


class FenceTests(unittest.TestCase):
    def test_fenced_block_after_an_introduction_is_the_file(self) -> None:
        raw = "Вот страница для кофейни:\n```html\n<html></html>\n```\nГотово."
        self.assertEqual(_strip_code_fence(raw), "<html></html>\n")

    def test_fence_without_language_and_plain_text(self) -> None:
        self.assertEqual(_strip_code_fence("```\nabc\n```"), "abc\n")
        self.assertEqual(_strip_code_fence("plain text"), "plain text")


class _RecordingModel:
    def __init__(self) -> None:
        self.messages: list[list[dict]] = []

    def model_available(self) -> bool:
        return True

    def chat(self, messages: list[dict]) -> str:
        self.messages.append(messages)
        return "null"


class ModelListingTests(unittest.TestCase):
    def test_model_gets_the_steps_of_every_template(self) -> None:
        templates = load_templates(DEFAULT_TEMPLATES_DIR)
        model = _RecordingModel()
        _ask_model("курс рубля каждый день в 10 утра в телеграм", templates, model, [])
        self.assertTrue(model.messages)
        listing = model.messages[0][1]["content"]
        for template in templates.values():
            self.assertIn(template.template_id, listing)
            for step in template.steps:
                self.assertIn(step.title, listing)


class DashboardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.html = DASHBOARD.read_text(encoding="utf-8")

    def test_chat_command_list_is_folded_by_default(self) -> None:
        self.assertIn('<details id="command-panel"', self.html)
        self.assertNotIn('<details id="command-panel" open', self.html)
        self.assertIn('<div id="command-list"></div></details>', self.html)

    def test_goal_reply_gets_approve_and_reject_buttons_that_only_fill_the_input(self) -> None:
        self.assertIn("matchAll(/\\/(approve|reject) ([0-9a-f]{8})\\b/g)", self.html)
        self.assertIn("$('message').value='/'+verb+' '+short+' '", self.html)
        self.assertNotIn("requestSubmit", self.html.split("matchAll(")[1].split("}}", 1)[0])

    def test_command_buttons_sit_where_the_command_is_first_written_without_duplicates(self) -> None:
        # Owner decision 2026-12-29: one set of buttons, placed at the first mention of the command.
        self.assertIn("const cmdLine=/^\\s*(?:Одобрить|Отменить|Отклонить):\\s*\\/(approve|reject)\\s+([0-9a-f]{8})\\s*$/", self.html)
        self.assertIn("if(!placed){const cmds=", self.html)

    def test_chat_history_is_behind_one_collapsed_button(self) -> None:
        self.assertIn('<details id="chat-history-panel" class="entry"><summary class="speech-toggle">История переписки</summary>', self.html)
        start = self.html.index('id="chat-history-panel"')
        self.assertLess(self.html.index('id="chat-session-toolbar"', start), self.html.index('id="history-archive"', start))
        self.assertLess(self.html.index('id="history-archive"', start), self.html.index("</details>", start + 1200))

    def test_speech_and_history_buttons_sit_side_by_side_at_the_bottom_of_the_chat(self) -> None:
        self.assertIn('<details id="speech-panel" class="entry"><summary class="speech-toggle">Озвучка ответов</summary>', self.html)
        row = self.html.index('class="chat-tools"')
        self.assertLess(self.html.index('id="chat-form"'), row)
        self.assertLess(self.html.index('id="speech-panel"'), self.html.index('id="chat-history-panel"'))
        self.assertLess(row, self.html.index('id="speech-panel"'))
        self.assertLess(self.html.index('id="speech-controls"'), self.html.index('id="chat-history-panel"'))

    def test_skills_section_is_in_the_menu(self) -> None:
        self.assertIn('<a href="#skills-panel">09 / СКИЛЛЫ</a>', self.html)


if __name__ == "__main__":
    unittest.main()
