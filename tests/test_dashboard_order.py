"""Numbered blocks on the dashboard must appear on the page in menu order (01..09)."""

import re
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class DashboardOrderTests(unittest.TestCase):
    def test_numbered_blocks_follow_menu_order(self) -> None:
        page = (PROJECT_ROOT / "web/local-dashboard.html").read_text(encoding="utf-8")
        main = page[page.index("<main"): page.index("</main>")]
        # top-level sections in main, in page order: (section id, section code if any)
        sections = re.findall(r'<section id="([^"]+)"[^>]*>(?:(?!<section).)*?class="section-code">(\d\d) /', main, re.S)
        numbers = [int(code) for _, code in sections]
        self.assertEqual(numbers, sorted(numbers), f"numbered blocks out of order: {sections}")
        self.assertEqual(numbers, list(range(min(numbers), max(numbers) + 1)), "numbers must not skip")


if __name__ == "__main__":
    unittest.main()
